"""
Introspection and trace I/O for Noēsis.

Provides a stable, read-only interface to past execution artifacts:
    • summary()  →  load episode summary JSON
    • events()   →  iterate or stream structured event logs
    • metrics()  →  extract computed metrics from summaries
    • list_runs() → enumerate prior runs with brief metadata
    • last()     →  return the most recent episode ID
    • paths()    →  resolve canonical file locations

Design goals:
    - Immutable by design (read-only surface)
    - Aligned with trace schema for easy analysis
    - Serves as the bridge between runtime episodes and the insight layer
"""
from __future__ import annotations
import os
from pathlib import Path, PureWindowsPath
import stat
import sys
from typing import Any, Dict, Iterator, List, Optional

from .trace.events import EVENTS_FILE, read_events
from .trace.summary import SUMMARY_FILE, read_summary
from .runtime.artifacts.manifest import MANIFEST_FILE_NAME, compute_sha256
from .context import RuntimeContext
from .infrastructure.episode_admission import _stored_name
from .infrastructure.layout import _resolve_episode_layout
from .interfaces.config import ConfigSnapshot
from .runtime.paths import NoesisPaths


def _episode_layout(
    context: RuntimeContext | None = None, *, snapshot: ConfigSnapshot | None = None,
) -> NoesisPaths:
    """Bind one context. A CLI snapshot must come from that same operation."""
    if context is None:
        from . import session_provider

        context = session_provider().current().context
    config = context.require("config", getattr(context.config_port, "__api_version__", "config/1.0-rc1"))
    provider = context.require("layout", "layout/1.0")
    if snapshot is None:
        snapshot = config.get()
    return _resolve_episode_layout(provider, runs_dir=snapshot.runs_dir)


def _episode_name(path: Path, info: os.stat_result) -> str:
    """Recover native spelling without following a differently cased link."""
    if sys.platform == "darwin":
        return _stored_name(path)
    if os.name == "nt":
        return path.resolve(strict=True).name
    try:
        alias = path.with_name(path.name.swapcase()).lstat()
    except FileNotFoundError:
        return path.name
    if not os.path.samestat(info, alias):
        return path.name
    return _stored_name(path)


def _episode_dir(episode_id: str, layout: NoesisPaths) -> Path | None:
    """Select one bundle before testing any artifact, even during listing."""
    if (not episode_id or episode_id in {".", ".."} or "\x00" in episode_id
            or Path(episode_id).name != episode_id or PureWindowsPath(episode_id).name != episode_id):
        raise ValueError("expected an episode ID, not a path")
    # Ordinary unknown IDs keep prospective paths and tolerant missing reads.
    if episode_id[:3].casefold() != "ep_":
        return None
    found = None
    for base in layout.episode_roots():
        candidate = base / episode_id
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            # A flat legacy store can be a project directory containing
            # unrelated files whose names also start with ep_.
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"unsafe episode directory: {candidate}")
        if found is not None:
            if not os.path.samestat(info, found.lstat()):
                raise OSError(f"ambiguous episode storage for {episode_id}")
            continue
        stored = _episode_name(candidate, info)
        if not stored.startswith("ep_"):
            continue
        found = candidate.with_name(stored)
        if base == layout.episodes_dir:
            break
    return found


def _check_directory(root: Path, identity: os.stat_result | None = None) -> os.stat_result:
    """Guard a retained physical path before probing any descendant."""
    for directory in (*reversed(root.parents), root):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(f"unsafe episode directory: {directory}")
    if identity is not None and not os.path.samestat(identity, info):
        raise OSError(f"episode directory changed: {root}")
    return info


def _check_artifact(
    root: Path, relative: str | Path, *, identity: os.stat_result | None = None,
) -> Path:
    """Never follow an artifact redirect out of the selected episode."""
    name = Path(relative)
    if not name.parts or name.anchor or ".." in name.parts:
        raise ValueError("expected a bundle-relative artifact")
    _check_directory(root, identity)
    current = root
    for part in name.parts:
        current /= part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError:
            break
        if stat.S_ISLNK(mode):
            raise OSError(f"unsafe artifact link: {current}")
    return root / name


# Public Read API

def summary(episode_id: str, *, context: RuntimeContext | None = None) -> Dict[str, Any]:
    """Return the parsed summary JSON for a given episode."""
    root = _episode_dir(episode_id, _episode_layout(context))
    if root is None:
        return {}
    _check_artifact(root, SUMMARY_FILE)
    return read_summary(root)


def events(episode_id: str, *, stream: bool = False, context: RuntimeContext | None = None):
    """
    Load event logs for a given episode.

    If `stream=True`, returns an iterator for on-the-fly consumption.
    """
    run_dir = _episode_dir(episode_id, _episode_layout(context))
    if run_dir is None:
        return iter(()) if stream else []
    if stream:
        identity = run_dir.lstat()

        def _it() -> Iterator[Dict[str, Any]]:
            _check_artifact(run_dir, EVENTS_FILE, identity=identity)
            yield from read_events(run_dir)

        return _it()
    _check_artifact(run_dir, EVENTS_FILE)
    return read_events(run_dir)


def metrics(episode_id: str) -> Dict[str, Any]:
    """Extract only the metrics section from an episode summary."""
    return summary(episode_id).get("metrics", {})


def list_runs(
    limit: int | None = 50,
    since: Optional[str] = None,
    *,
    context: RuntimeContext | None = None,
    strict_manifest: bool = False,
) -> List[Dict[str, Any]]:
    """
    Return a list of recent runs with brief metadata.

    Each entry includes:
        - episode_id
        - task
        - started_at
        - flags
        - success metric (if available)
    """
    rows = _listed_runs(_episode_layout(context), limit, strict_manifest=strict_manifest)
    return [row for _, _, row in rows]


def _listed_runs(
    layout: NoesisPaths, limit: int | None = 50, *, strict_manifest: bool = False,
) -> list[tuple[Path, os.stat_result, dict[str, Any]]]:
    """Keep a row and its physical source together for internal renderers."""
    rows: list[tuple[Path, os.stat_result, dict[str, Any]]] = []
    seen: set[str] = set()
    for base in layout.episode_roots():
        try:
            names = os.listdir(base)
        except FileNotFoundError:
            continue
        for episode_id in names:
            if not episode_id.startswith("ep_") or episode_id in seen:
                continue
            p = _episode_dir(episode_id, layout)
            if p is None or p.name in seen:
                continue
            seen.add(p.name)
            identity = p.lstat()
            if not _check_artifact(p, SUMMARY_FILE, identity=identity).exists():
                continue
            s = read_summary(p)
            manifest_meta = s.get("manifest") or {}
            manifest_status = None
            if strict_manifest:
                manifest_status = _verify_manifest(p, manifest_meta, identity=identity)
                if manifest_meta is not None and manifest_status is not None:
                    manifest_meta["status"] = manifest_status
            rows.append((p, identity, {
                "episode_id": s.get("episode_id"),
                "task": s.get("task"),
                "started_at": s.get("started_at"),
                "flags": s.get("flags", {}),
                "success": s.get("metrics", {}).get("success"),
                "veto_count": s.get("metrics", {}).get("veto_count"),
                "duration_sec": s.get("duration_sec"),
                "status": s.get("status"),
                "outcome": s.get("outcome"),
                "process": s.get("process"),
                "manifest": manifest_meta,
                "manifest_status": manifest_status,
            }))

    rows.sort(key=lambda r: r[2].get("started_at") or "", reverse=True)
    return rows[:limit] if limit is not None else rows


def last(*, context: RuntimeContext | None = None) -> Optional[str]:
    """Return the ID of the most recent episode, if any."""
    rows = list_runs(limit=1, context=context)
    return rows[0]["episode_id"] if rows else None


def paths(episode_id: str, *, context: RuntimeContext | None = None) -> Dict[str, str]:
    """Return canonical file paths for the given episode."""
    layout = _episode_layout(context)
    d = _episode_dir(episode_id, layout)
    if d is None:
        d = layout.episodes_dir / episode_id
    else:
        for name in (EVENTS_FILE, SUMMARY_FILE, MANIFEST_FILE_NAME):
            _check_artifact(d, name)
    return {
        "dir": str(d),
        "events": str(d / EVENTS_FILE),
        "summary": str(d / SUMMARY_FILE),
        "manifest": str(d / MANIFEST_FILE_NAME),
    }



# Internal Helpers

def _verify_manifest(
    run_dir: Path, manifest_meta: Dict[str, Any], *, identity: os.stat_result | None = None,
) -> str | None:
    path = manifest_meta.get("path") or MANIFEST_FILE_NAME
    sha = manifest_meta.get("sha256")
    manifest_path = _check_artifact(run_dir, path, identity=identity)
    if not manifest_path.exists():
        return "missing"
    actual = compute_sha256(manifest_path)
    if sha and actual != sha:
        return "mismatch"
    return "ok"
