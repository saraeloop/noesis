"""Local writer admission for canonical and legacy episode stores."""
from __future__ import annotations

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import sys
from typing import Iterator

from noesis.domain.run_lifecycle import RunLifecycleError, RunSealedError
from noesis.infrastructure.immutability import FinalizationSealStatus
from noesis.infrastructure.locking import try_episode_lock
from noesis.runtime.paths import NoesisPaths


def validate_episode_layout(layout: NoesisPaths) -> None:
    """Reject nested stores before layout initialization can touch evidence."""
    for path in (layout.root, layout.episodes_dir, layout.processes_dir, layout.index_dir):
        physical = path.resolve()
        parents = (physical, *physical.parents)
        if sum(p.name.casefold() == ".noesis" for p in parents) > 1:
            raise RunLifecycleError("ambiguous nested episode storage")
        for parent in parents:
            if parent.name.casefold().startswith("ep_") and (
                (parent / "events.jsonl").exists() or (parent / "final.json").exists()
            ):
                raise RunLifecycleError("cannot create a store inside episode evidence")


def _location(layout: NoesisPaths, episode_id: str, fresh: bool) -> Path:
    if not re.fullmatch(r"ep_[A-Za-z0-9_-]+", episode_id):
        raise RunLifecycleError("expected an episode ID")
    found = None
    for root in layout.episode_roots():
        candidate = root / episode_id
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise RunLifecycleError("unsafe episode directory")
        physical = candidate.resolve(strict=True)
        physical = physical.with_name(_stored_name(physical))
        if fresh or (found is not None and not physical.samefile(found)):
            raise RunLifecycleError("episode already exists or has ambiguous storage")
        found = physical
    if fresh:
        return layout.episodes_dir.resolve(strict=True) / episode_id
    if found is None:
        raise FileNotFoundError(f"run '{episode_id}' was not found")
    if FinalizationSealStatus().is_sealed(found):
        raise RunSealedError(f"run '{episode_id}' is sealed and cannot accept lifecycle mutations")
    return found


def _stored_name(path: Path) -> str:
    """Use the actual directory spelling even on case-insensitive volumes."""
    if sys.platform == "darwin":
        import fcntl

        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return Path(os.fsdecode(raw.partition(b"\0")[0])).name
        finally:
            os.close(fd)

    # Windows resolves long names via Path.resolve. On a case-sensitive
    # store avoid scanning all siblings every time an episode is opened.
    alias = path.with_name(path.name.swapcase())
    if os.name == "nt" or not alias.exists() or not alias.samefile(path):
        return path.name
    info = path.stat()
    with os.scandir(path.parent) as entries:
        for entry in entries:
            if entry.inode() == info.st_ino and os.path.samestat(info, entry.stat(follow_symlinks=False)):
                return entry.name
    raise RunLifecycleError("cannot establish physical episode store name")


def _lock_path(directory: Path) -> Path:
    store = directory.parent
    roots = [p for p in (store, *store.parents) if p.name.casefold() == ".noesis"]
    if len(roots) > 1:
        raise RunLifecycleError("ambiguous nested episode storage")
    home = roots[0].parent if roots else store.parent
    # Never place a lock inside an existing legacy or canonical bundle.
    if any(p.name.startswith("ep_") and (p / "events.jsonl").exists() for p in (home, *home.parents)):
        raise RunLifecycleError("coordination inside episode evidence is unsafe")
    relative = Path()
    parent = home
    for component in store.relative_to(home).parts:
        parent = parent / component
        relative /= _stored_name(parent)
    key = sha256(os.fsencode(relative)).hexdigest()
    return home / ".noesis-locks" / "episodes" / key / f"{directory.name}.lock"


@contextmanager
def admit_episode(layout: NoesisPaths, episode_id: str, *, fresh: bool = False) -> Iterator[Path]:
    """Resolve once, take ownership and revalidate before exposing a writable path."""
    try:
        directory = _location(layout, episode_id, fresh)
        anchor = directory.parent if fresh else directory
        identity = anchor.stat()
        lock_path = _lock_path(directory)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RunLifecycleError("cannot resolve episode storage") from exc
    with try_episode_lock(lock_path):
        try:
            current = _location(layout, episode_id, fresh)
            if current != directory or not os.path.samestat(identity, anchor.stat()):
                raise RunLifecycleError("episode storage changed during admission")
        except OSError as exc:
            raise RunLifecycleError("cannot revalidate episode storage") from exc
        if directory.name != episode_id:
            raise RunLifecycleError("episode ID must match the stored spelling")
        yield directory
