"""Local writer admission for canonical and legacy episode stores."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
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
from noesis.infrastructure.layout import _bind_episode_roots, _stock_layout
from noesis.interfaces.paths import LayoutPort
from noesis.runtime.paths import (
    NoesisPaths, _default_workspace, _episode_read_paths, _legacy_episode_candidates,
    _native_name, _physical_directory, _primary_layout, legacy_process_roots,
)


def validate_episode_id(episode_id: str) -> None:
    if not re.fullmatch(r"ep_[A-Za-z0-9_-]+", episode_id):
        raise RunLifecycleError("expected an episode ID")


def _anchors(layout: NoesisPaths) -> tuple[Path, ...]:
    return (layout.root, layout.episodes_dir, layout.processes_dir, layout.index_dir)


@dataclass(frozen=True)
class EpisodeStorage:
    """One provider choice. Only the stock layout has additional write vetoes."""

    provider: LayoutPort
    runs_dir: Path
    workspace: Path | None
    custom: NoesisPaths | None = None

    @classmethod
    def bind(cls, provider: LayoutPort, runs_dir: Path, workspace: Path | None) -> EpisodeStorage:
        if _stock_layout(provider):
            return cls(provider, runs_dir, workspace)
        # Do not call the port again, including when checking under the lock.
        if workspace is not None:
            workspace = workspace.expanduser().resolve()
        resolved = provider.resolve(workspace=workspace, runs_dir=runs_dir)
        if resolved is None:
            raise RunLifecycleError("layout provider returned no storage")
        return cls(provider, runs_dir, workspace, resolved)

    def members(self) -> NoesisPaths:
        if self.custom is None:
            return _episode_read_paths(self.runs_dir)
        return _bind_episode_roots(self.custom)

    def check(self, layout: NoesisPaths, directory: Path, *, fresh: bool) -> None:
        """After membership, check physical agreement and old conflict-only roots."""
        validate_episode_layout(layout)
        if directory.parent != layout.episodes_dir:
            _validate_store(directory.parent)
        if self.custom is not None:
            for path in _anchors(layout):
                _physical_directory(path.absolute())
            return
        base, primary = self._primary(layout)
        for path in self._protected_roots(layout, primary, base):
            _check_collision(path, directory, base=base, fresh=fresh)

    def _primary(self, layout: NoesisPaths) -> tuple[Path, NoesisPaths]:
        base = _default_workspace(self.workspace, self.runs_dir)
        primary = _primary_layout(workspace=base, runs_dir=self.runs_dir)
        for expected, actual in zip(_anchors(layout), _anchors(primary)):
            if _physical_directory(actual.absolute()) != expected:
                raise RunLifecycleError("inconsistent episode storage")

        return base, primary

    def _protected_roots(self, layout: NoesisPaths, primary: NoesisPaths, base: Path) -> set[Path]:
        # W, W/.noesis and W/.noesis/episodes share W's historical
        # parent/runs veto even when an explicit workspace was supplied.
        root = layout.root
        store = root.parent if root.name == ".noesis" else root
        protected = _legacy_episode_candidates(base, self.runs_dir, primary.root)
        if primary.root != root:
            # A named .noesis may point to a direct layout with its own
            # historical guards. Both spellings describe the same owner.
            protected.extend(_legacy_episode_candidates(base, store, root))
        protected.append(store.parent / "runs")
        configured = _native_name(self.runs_dir.expanduser().absolute(), "episodes")
        named = configured.parent if configured.name == "episodes" else configured
        named = _native_name(named, ".noesis")
        if named.name == ".noesis" and named.resolve() == root:
            # A linked .noesis also had a caller-visible workspace.
            configured = named.parent
            protected.extend((configured, configured / "runs"))
        # The workspace and its .noesis child can be independent links.
        # Keep the parent guard on both sides of the first traversal.
        protected.extend((configured.parent / "runs", _physical_directory(configured).parent / "runs"))
        return set(protected).difference(layout.episode_roots(), (primary.root, root))

    def execution_layout(self, layout: NoesisPaths) -> NoesisPaths:
        """Process history is required by execution, never by episode selection."""
        if self.custom is not None:
            return replace(layout, legacy_process_dirs=self.custom.legacy_process_dirs)
        # Registry history depends on the original spelling of linked roots.
        base, primary = self._primary(layout)
        history = legacy_process_roots(
            workspace=base, runs_dir=self.runs_dir, root=primary.root, processes_dir=primary.processes_dir,
        )
        return replace(layout, legacy_process_dirs=history)


def _check_collision(path: Path, directory: Path, *, base: Path, fresh: bool) -> None:
    """Inspect only this ID. Excluded roots can never supply evidence or a lock."""
    try:
        # A regular file used as a verification workspace cannot contain runs.
        # Preserve the verification layer's workspace_unavailable verdict.
        if path == base / "runs" and base.is_file():
            return
        candidate = _physical_directory(path) / directory.name
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            return
        if not fresh and stat.S_ISDIR(info.st_mode) and os.path.samestat(info, directory.stat()):
            return
    except (OSError, RuntimeError):
        raise RunLifecycleError("cannot establish episode storage safety") from None
    raise RunLifecycleError("episode already exists or has ambiguous storage")


def validate_episode_layout(layout: NoesisPaths) -> None:
    """Reject nested stores before layout initialization can touch evidence."""
    for path in _anchors(layout):
        _validate_store(path)


def _validate_store(path: Path) -> None:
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
    validate_episode_id(episode_id)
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
        return layout.episodes_dir.resolve() / episode_id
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


def _identities(layout: NoesisPaths, directory: Path, *, fresh: bool) -> dict[Path, tuple[int, int]]:
    identities = {}
    for path in (*_anchors(layout), directory.parent):
        try:
            info = path.stat()
        except FileNotFoundError:
            if path == directory.parent:
                raise
            continue
        identities[path] = (info.st_dev, info.st_ino)
    if not fresh:
        info = directory.stat()
        identities[directory] = (info.st_dev, info.st_ino)
    return identities


@contextmanager
def admit_episode(
    layout: NoesisPaths, episode_id: str, *, fresh: bool = False, storage: EpisodeStorage | None = None,
) -> Iterator[Path]:
    """Resolve once, take ownership and revalidate before exposing a writable path."""
    try:
        directory = _location(layout, episode_id, fresh)
        if storage is not None:
            storage.check(layout, directory, fresh=fresh)
            if fresh:
                storage.provider.ensure(storage.execution_layout(layout))
        identities = _identities(layout, directory, fresh=fresh)
        lock_path = _lock_path(directory)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise RunLifecycleError("cannot resolve episode storage") from exc
    with try_episode_lock(lock_path) as key:
        try:
            members = storage.members() if storage else layout
            current = _location(members, episode_id, fresh)
            if storage is not None:
                storage.check(members, current, fresh=fresh)
            sidecar = lock_path.lstat()
            if (key != (sidecar.st_dev, sidecar.st_ino) or sidecar.st_nlink != 1
                    or current != directory or _anchors(members) != _anchors(layout)
                    or _identities(members, current, fresh=fresh) != identities
                    or _lock_path(current) != lock_path):
                raise RunLifecycleError("episode storage changed during admission")
        except OSError as exc:
            raise RunLifecycleError("cannot revalidate episode storage") from exc
        if directory.name != episode_id:
            raise RunLifecycleError("episode ID must match the stored spelling")
        yield directory
