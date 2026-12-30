"""Runtime helpers for resolving the Noēsis on-disk layout."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import stat
from typing import Iterable

__all__ = [
    "NoesisPaths",
    "resolve_noesis_paths",
    "resolve_noesis_root",
    "legacy_episode_roots",
    "legacy_process_roots",
    "find_episode_dir",
]


@dataclass(frozen=True, slots=True)
class NoesisPaths:
    """Resolved Noēsis filesystem layout."""

    root: Path
    episodes_dir: Path
    processes_dir: Path
    index_dir: Path
    legacy_episode_dirs: tuple[Path, ...] = ()
    legacy_process_dirs: tuple[Path, ...] = ()

    def episode_roots(self) -> tuple[Path, ...]:
        return (self.episodes_dir,) + self.legacy_episode_dirs

    def process_roots(self) -> tuple[Path, ...]:
        return (self.processes_dir,) + self.legacy_process_dirs


def resolve_noesis_paths(*, workspace: Path | None, runs_dir: Path) -> NoesisPaths:
    base = _default_workspace(workspace, runs_dir)
    primary = _primary_layout(workspace=base, runs_dir=runs_dir)
    legacy_episodes = legacy_episode_roots(
        workspace=base, runs_dir=runs_dir, root=primary.root, episodes_dir=primary.episodes_dir,
    )
    legacy_processes = legacy_process_roots(
        workspace=base, runs_dir=runs_dir, root=primary.root, processes_dir=primary.processes_dir,
    )
    return NoesisPaths(
        primary.root, primary.episodes_dir, primary.processes_dir, primary.index_dir,
        tuple(legacy_episodes), tuple(legacy_processes),
    )


def _primary_layout(*, workspace: Path, runs_dir: Path) -> NoesisPaths:
    resolved_runs = runs_dir.expanduser().resolve()
    root = resolve_noesis_root(workspace=workspace, runs_dir=resolved_runs)
    if resolved_runs.name == "episodes" and resolved_runs.parent.name == ".noesis":
        episodes_dir = resolved_runs
        processes_dir = resolved_runs.parent / "processes"
    elif resolved_runs.name == ".noesis":
        episodes_dir = resolved_runs / "episodes"
        processes_dir = resolved_runs / "processes"
    else:
        episodes_dir = root / "episodes"
        processes_dir = root / "processes"
    return NoesisPaths(root, episodes_dir, processes_dir, root / "index")


def resolve_noesis_root(*, workspace: Path, runs_dir: Path) -> Path:
    workspace = workspace.expanduser().resolve()
    return _runtime_root(runs_dir.expanduser().resolve())


def _runtime_root(runs_dir: Path, *, episode_only: bool = False) -> Path:
    def present(path: Path) -> bool:
        if not episode_only:
            return path.exists()
        # Classify first, then validate a derived location before following it.
        try:
            path.lstat()
        except FileNotFoundError:
            return False
        return True

    if runs_dir.name == "episodes" and runs_dir.parent.name == ".noesis":
        return runs_dir.parent
    if runs_dir.name == ".noesis":
        return runs_dir
    candidate = runs_dir / ".noesis"
    # Prefer an explicit runs_dir even if it does not yet exist.
    if present(candidate):
        return candidate
    if present(runs_dir):
        if present(runs_dir / "episodes"):
            return runs_dir
        return candidate
    # runs_dir missing: treat it as authoritative and create under it
    return candidate


def _physical_directory(path: Path) -> Path:
    """Anchor a configured directory, allowing a missing suffix, never a broken link."""
    if ".." in path.parts:
        # Validate the prefix before cancelling a component. Non-strict
        # resolve would discard broken links and regular files before "..".
        index = path.parts.index("..")
        prefix = _physical_directory(Path(*path.parts[:index]))
        return _physical_directory(prefix.parent.joinpath(*path.parts[index + 1:]))
    try:
        info = path.lstat()
    except FileNotFoundError:
        if path.parent == path:
            raise
        return _physical_directory(path.parent) / path.name
    # Validate the actual walk, including any components inside a link.
    if stat.S_ISLNK(info.st_mode):
        info = path.stat()
    if not stat.S_ISDIR(info.st_mode):
        raise NotADirectoryError(str(path))
    return path.resolve(strict=True)


def _eligible_episode_roots(root: Path) -> tuple[Path, ...]:
    """S2 physical membership. Independent of migration and collision inventories."""
    episodes = root / "episodes"
    candidates: tuple[Path, ...]
    if root.name == ".noesis":
        workspace = root.parent
        candidates = (episodes, workspace, workspace / "runs", root / "runs", episodes / "runs")
    else:
        candidates = (episodes, root / "runs")

    # A link between eligible roots adds no member. Do not inspect a foreign
    # target just to determine whether an excluded location contains evidence.
    roots: list[Path] = []
    aliases: dict[Path, Path] = {}
    for path in candidates:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path == episodes:
                roots.append(path)
            continue
        if stat.S_ISLNK(info.st_mode):
            link = path.readlink()
            # Only leading parent components are safe to collapse without
            # traversing intervening (possibly linked) directories.
            parts = link.parts
            while parts and parts[0] == "..":
                parts = parts[1:]
            target = Path(os.path.normpath(path.parent / link))
            if path == episodes or ".." in parts or target not in candidates:
                raise OSError(f"unsafe episode root: {path}")
            aliases[path] = target
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(str(path))
        roots.append(path)
    for source in aliases:
        target = source
        visited: set[Path] = set()
        while target in aliases:
            if target in visited:
                raise OSError(f"cyclic episode root: {source}")
            visited.add(target)
            target = aliases[target]
        target.stat()  # A dangling redirect is not an absent optional root.
    return tuple(roots)


def _native_name(path: Path, expected: str) -> Path:
    """Normalize a conventional suffix only when the volume equates the names."""
    if path.name != expected and path.name.casefold() == expected:
        conventional = path.with_name(expected)
        try:
            if os.path.samestat(path.lstat(), conventional.lstat()):
                return conventional
        except FileNotFoundError:
            pass
    return path


def _episode_read_paths(runs_dir: Path) -> NoesisPaths:
    """Resolve stock episode locations without probing process or migration history."""
    configured = _physical_directory(runs_dir.expanduser().absolute())
    configured = _native_name(configured, "episodes")
    if configured.name == "episodes":
        configured = _native_name(configured.parent, ".noesis") / configured.name
    configured = _native_name(configured, ".noesis")
    root = _native_name(_physical_directory(_runtime_root(configured, episode_only=True)), ".noesis")
    canonical, *legacy = _eligible_episode_roots(root)
    return NoesisPaths(root, canonical, root / "processes", root / "index", tuple(legacy))


def legacy_episode_roots(
    *,
    workspace: Path,
    runs_dir: Path,
    root: Path,
    episodes_dir: Path,
) -> tuple[Path, ...]:
    candidates = _legacy_episode_candidates(workspace, runs_dir, root)
    return _dedupe_paths(path for path in candidates if _is_legacy_root(path, root, episodes_dir))


def _legacy_episode_candidates(workspace: Path, runs_dir: Path, root: Path) -> list[Path]:
    return [
        runs_dir.expanduser().resolve(),
        runs_dir.expanduser().resolve() / "runs",
        workspace.expanduser().resolve() / "runs",
        root / "runs",
        root.parent / ".noesis" / "runs",
    ]


def legacy_process_roots(
    *,
    workspace: Path,
    runs_dir: Path,
    root: Path,
    processes_dir: Path,
) -> tuple[Path, ...]:
    # A store can be configured as W, W/.noesis or W/.noesis/episodes.
    # All three must discover the same pre-migration process histories.
    physical_root = root.resolve()
    configured = runs_dir.expanduser().absolute()
    stores = [configured.resolve()]
    if root.name == ".noesis":
        stores.extend((physical_root.parent, physical_root / "episodes"))
        # Keep the caller-visible parent of a linked .noesis as well as
        # its physical parent. The link may be inside the workspace.
        named_root = configured.parent if configured.name == "episodes" else configured
        if named_root.name == ".noesis" and named_root.resolve() == physical_root:
            stores.append(named_root.parent)
        if (workspace / ".noesis").resolve() == physical_root:
            stores.append(workspace)
    candidates = [
        workspace.expanduser().resolve() / "runs" / "processes",
        physical_root / "runs" / "processes",
    ]
    for store in _dedupe_paths(stores):
        candidates.extend((store / "processes", store / "runs" / "processes"))
    canonical = processes_dir.resolve()
    resolved = (path.resolve() for path in candidates if path.is_dir())
    return _dedupe_paths(path for path in resolved if path not in (physical_root, canonical))


def find_episode_dir(episode_id: str, paths: NoesisPaths) -> Path | None:
    for root in paths.episode_roots():
        candidate = root / episode_id
        if candidate.exists():
            return candidate
    return None


def _is_legacy_root(path: Path, root: Path, canonical: Path) -> bool:
    if path == root or path == canonical:
        return False
    return path.exists()


def _dedupe_paths(paths: Iterable[Path]) -> tuple[Path, ...]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        if path in seen:
            continue
        seen.add(path)
        result.append(path)
    return tuple(result)


def _default_workspace(workspace: Path | None, runs_dir: Path) -> Path:
    if workspace is not None:
        return workspace.expanduser().resolve()
    runs_dir = runs_dir.expanduser()
    if runs_dir.is_absolute():
        return runs_dir.parent.resolve()
    return Path.cwd().resolve()
