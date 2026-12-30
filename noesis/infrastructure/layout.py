"""Filesystem-backed layout resolver for Noēsis artifacts."""
from __future__ import annotations

from dataclasses import dataclass
from inspect import getattr_static
from pathlib import Path

from noesis.interfaces.paths import LayoutPort
from noesis.runtime.paths import NoesisPaths, _episode_read_paths, _physical_directory, resolve_noesis_paths

__all__ = ["FileSystemLayoutResolver"]


@dataclass(slots=True)
class FileSystemLayoutResolver(LayoutPort):
    """Resolve layout paths and ensure directories exist."""

    __api_version__ = "layout/1.0"

    def resolve(self, *, workspace: Path | None, runs_dir: Path) -> NoesisPaths:
        return resolve_noesis_paths(workspace=workspace, runs_dir=runs_dir)

    def _resolve_episodes(self, runs_dir: Path) -> NoesisPaths:
        return _episode_read_paths(runs_dir)

    def ensure(self, layout: NoesisPaths) -> None:
        layout.root.mkdir(parents=True, exist_ok=True)
        layout.episodes_dir.mkdir(parents=True, exist_ok=True)
        layout.processes_dir.mkdir(parents=True, exist_ok=True)
        layout.index_dir.mkdir(parents=True, exist_ok=True)

_STOCK_RESOLVE = FileSystemLayoutResolver.resolve


def _stock_layout(provider: LayoutPort) -> bool:
    return type(provider) is FileSystemLayoutResolver and getattr_static(provider, "resolve") is _STOCK_RESOLVE


def _resolve_episode_layout(provider: LayoutPort, *, runs_dir: Path) -> NoesisPaths:
    """Only the unchanged stock provider can omit full-layout discovery."""
    if _stock_layout(provider):
        return provider._resolve_episodes(runs_dir)
    return _bind_episode_roots(provider.resolve(workspace=None, runs_dir=runs_dir))


def _bind_episode_roots(layout: NoesisPaths) -> NoesisPaths:
    # Honor custom membership, including redirects and relative roots. Bind
    # locations now so lazy iteration cannot follow a changed cwd or alias.
    canonical, *legacy = (_physical_directory(p.absolute()) for p in layout.episode_roots())
    return NoesisPaths(layout.root, canonical, layout.processes_dir, layout.index_dir, tuple(legacy))
