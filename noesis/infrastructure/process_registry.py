"""Filesystem-backed process registry."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence
import json
import logging
import stat

from noesis.domain.process import PROCESS_SCHEMA_VERSION, Process, ProcessKind
from noesis.interfaces.process import ProcessRegistryPort
from noesis.runtime.serialization import atomic_write_json
from noesis.infrastructure.locking import file_lock
from noesis.runtime.utils import now as now_str, parse_iso8601

INDEX_SCHEMA_VERSION = "process_registry/1.0"
INDEX_FILE_NAME = "index.json"

__all__ = ["FileProcessRegistry", "FileProcessRegistryFactory", "list_processes"]


def _utc_now() -> datetime:
    parsed = parse_iso8601(now_str())
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    payload = dict(pairs)
    if len(payload) != len(pairs):
        raise ValueError("duplicate process record field")
    return payload


def _validate_record(process_id: str, payload: dict[str, object]) -> None:
    # Legacy flat records can omit next_run_index. Never let from_dict's
    # defaults or numeric coercions turn damaged counters into new allocations.
    if payload.get("schema_version") == PROCESS_SCHEMA_VERSION:
        for key in (
            "kind",
            "status",
            "active_run_id",
            "last_run_outcome",
            "last_heartbeat_at",
            "updated_at",
            "next_run_index",
        ):
            if key not in payload:
                raise ValueError(f"missing {key} for process: {process_id}")
    # Escaped unpaired surrogates parse as strings but cannot be republished
    # in the UTF-8 record or name index.
    for value in payload.values():
        if isinstance(value, str):
            value.encode("utf-8")
    for key in ("active_run_id", "last_run_outcome"):
        if payload.get(key) is not None and not isinstance(payload[key], str):
            raise ValueError(f"invalid {key} for process: {process_id}")
    for key in ("last_heartbeat_at", "updated_at"):
        if key in payload and not isinstance(payload[key], str):
            raise ValueError(f"invalid {key} for process: {process_id}")
    if (
        payload.get("status", "idle") not in ("idle", "running", "stale", "error")
        or payload.get("kind", "oneshot") not in ("oneshot", "loop", "workflow")
        or not isinstance(payload.get("process_name"), str)
        or not payload["process_name"]
    ):
        raise ValueError(f"invalid process metadata: {process_id}")
    current = payload.get("run_index")
    following = payload.get("next_run_index")
    if (
        payload.get("process_id") != process_id
        or payload.get("schema_version", "process/1.0") not in ("process/1.0", PROCESS_SCHEMA_VERSION)
        or type(current) is not int
        or current < 0
        or ("next_run_index" in payload and (type(following) is not int or following <= current))
    ):
        raise ValueError(f"invalid process record: {process_id}")


def _has_nested_directory(root: Path, process_id: str) -> bool:
    try:
        info = (root / process_id).lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISDIR(info.st_mode):
        return True
    # A valid flat ID may itself end in .json or .lock.
    if stat.S_ISREG(info.st_mode) and process_id.endswith((".json", ".lock")):
        return False
    raise ValueError(f"unsafe process directory: {process_id}")


def _compatible_successor(current: Process, source: Process) -> bool:
    """A retained legacy copy can be older than the canonical record."""
    if (
        current.created_at != source.created_at
        or current.process_name != source.process_name
        or current.kind != source.kind
    ):
        return False
    if current.run_index >= source.next_run_index:
        return True
    if current.run_index != source.run_index or current.next_run_index < source.next_run_index:
        return False
    # Heartbeat, reservation and completion can all keep the same run index.
    if current.active_run_id == source.active_run_id:
        return current.status == source.status and current.last_run_outcome == source.last_run_outcome
    return (
        source.active_run_id is not None
        and current.active_run_id is None
        and current.status in ("idle", "error")
    )


@dataclass(slots=True)
class FileProcessRegistry(ProcessRegistryPort):
    """Store process records as JSON files plus a lightweight index."""

    root: Path
    now: Callable[[], datetime] = _utc_now
    legacy_roots: tuple[Path, ...] = field(default=(), kw_only=True)

    @staticmethod
    def _read(path: Path, process_id: str) -> Process | None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"unsafe process record: {process_id}")
        raw = path.read_text(encoding="utf-8")
        try:
            payload = json.loads(raw, object_pairs_hook=_unique_fields)
        except RecursionError as exc:
            raise ValueError(f"excessive nesting in process record: {process_id}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"invalid process record: {process_id}")
        _validate_record(process_id, payload)
        process = Process.from_dict(payload)
        times = (process.created_at, process.last_seen_at, process.last_heartbeat_at, process.updated_at)
        if any(value.tzinfo is None for value in times):
            raise ValueError(f"missing timezone for process: {process_id}")
        return process

    @classmethod
    def _read_root(cls, root: Path, process_id: str) -> Process | None:
        flat = cls._read(root / f"{process_id}.json", process_id)
        if not _has_nested_directory(root, process_id):
            return flat
        nested = cls._read(root / process_id / "process.json", process_id)
        if nested is None or (flat is not None and flat != nested):
            raise ValueError(f"incomplete or conflicting nested process record: {process_id}")
        return nested

    def get(self, process_id: str) -> Process | None:
        self._process_path(process_id)
        return self._reconcile(process_id, self._read_root(self.root, process_id))

    def _reconcile(self, process_id: str, canonical: Process | None) -> Process | None:
        # Establish one unambiguous source before considering a successor.
        # A high canonical counter cannot explain two competing histories.
        source = None
        for root in self.legacy_roots:
            legacy = self._read_root(root, process_id)
            if legacy is None:
                continue
            if source is not None and legacy != source:
                raise ValueError(f"conflicting legacy process records: {process_id}")
            source = legacy
        if canonical is None:
            return source
        if source is not None and not _compatible_successor(canonical, source):
            raise ValueError(f"conflicting legacy process record: {process_id}")
        return canonical

    def get_by_name(self, process_name: str) -> Process | None:
        # Match the original sorted rebuild, even for duplicate labels.
        return next((p for p in reversed(self.list()) if p.process_name == process_name), None)

    def list(self) -> Sequence[Process]:
        return self._list_from((self.root, *self.legacy_roots))

    def _list_from(self, roots: tuple[Path, ...]) -> Sequence[Process]:
        # An interrupted index publication can leave valid but incomplete JSON.
        # Discover records directly and never repair the cache on a read.
        ids: set[str] = set()
        for root in roots:
            if not root.is_dir():
                continue
            for path in root.iterdir():
                try:
                    mode = path.lstat().st_mode
                except OSError:
                    continue
                if stat.S_ISDIR(mode):
                    ids.add(path.name)
                elif stat.S_ISREG(mode) and path.suffix == ".json" and path.name != INDEX_FILE_NAME:
                    ids.add(path.stem)
        processes = []
        for process_id in sorted(ids):
            try:
                process = self.get(process_id)
            except (ValueError, OSError):
                continue
            if process is not None:
                processes.append(process)
        return processes

    def upsert(self, process: Process) -> None:
        def apply(current: Process | None) -> Process:
            # Two legacy callers can both read the same running generation.
            # Only the first completion may publish its lifecycle fields.
            if (
                current is not None
                and current.run_index == process.run_index > 0
                and current.active_run_id is None
                and current.status in ("idle", "error")
            ):
                return replace(
                    current,
                    process_name=process.process_name,
                    kind=process.kind,
                    next_run_index=max(current.next_run_index, process.next_run_index),
                )
            return process

        self.update_process(process.process_id, apply)

    def _check_flat_writer(self, process_id: str, path: Path) -> None:
        # A flat writer must never start a second history for an existing ID.
        for root in (self.root, *self.legacy_roots):
            if _has_nested_directory(root, process_id):
                raise ValueError(f"nested process record is read-only: {process_id}")
            if root != self.root and not path.exists() and (root / path.name).exists():
                raise ValueError(f"legacy process requires migration: {process_id}")

    def update_process(self, process_id: str, change: Callable[[Process | None], Process]) -> Process:
        """Apply a short lifecycle transition to the latest flat record."""
        path = self._process_path(process_id)
        self._check_flat_writer(process_id, path)
        with file_lock(self._lock_path(process_id)):
            self._check_flat_writer(process_id, path)
            current = self.get(process_id)
            updated = change(current)
            if updated == current:
                return updated
            # A delayed legacy upsert cannot rewind a counter or resurrect
            # ownership after the current allocation has already completed.
            if current is not None:
                if updated.run_index < current.run_index or updated.next_run_index < current.next_run_index:
                    return current
                if (
                    updated.run_index == current.run_index
                    and updated.active_run_id is not None
                    and updated.active_run_id != current.active_run_id
                ):
                    return current
            payload = updated.to_dict()
            payload["schema_version"] = PROCESS_SCHEMA_VERSION
            _validate_record(process_id, payload)
            self._reconcile(process_id, updated)
            atomic_write_json(path, payload)
            if current is None or current.process_name != updated.process_name:
                try:
                    self._publish_index()
                except OSError:
                    # The allocation is already durable. A failed cache write
                    # must not tell the caller to repeat it.
                    logging.getLogger(__name__).warning("Process index update failed", exc_info=True)
            return updated

    def _publish_index(self) -> None:
        # Only membership and label changes need a shared lock. Never take
        # another process lock here. Record replacements are atomic.
        with file_lock(self.root / "index.lock"):
            processes = self._list_from((self.root,))
            atomic_write_json(
                self.root / INDEX_FILE_NAME,
                {
                    "schema_version": INDEX_SCHEMA_VERSION,
                    "updated_at": now_str(),
                    "process_ids": [p.process_id for p in processes],
                    "by_name": {p.process_name: p.process_id for p in processes},
                },
            )

    def allocate_run(
        self,
        process_id: str,
        *,
        process_name: str | None = None,
        kind: ProcessKind = "oneshot",
        run_id: str | None = None,
    ) -> Process:
        def allocate(process: Process | None) -> Process:
            timestamp = self.now()
            if process is None:
                if not process_name:
                    raise ValueError("process_name is required to create a process record")
                process = Process(
                    process_id=process_id, process_name=process_name, kind=kind, created_at=timestamp
                )
            elif process_name is not None and process_name != process.process_name:
                raise ValueError(f"process name mismatch: {process_id}")
            return replace(
                process,
                status="running",
                last_seen_at=timestamp,
                last_heartbeat_at=timestamp,
                updated_at=timestamp,
                active_run_id=run_id,
                run_index=process.next_run_index,
                next_run_index=process.next_run_index + 1,
            )

        return self.update_process(process_id, allocate)

    def heartbeat(self, process_id: str) -> Process:
        def refresh(process: Process | None) -> Process:
            if process is None:
                raise KeyError(f"unknown process_id: {process_id}")
            timestamp = self.now()
            return replace(process, last_seen_at=timestamp, last_heartbeat_at=timestamp, updated_at=timestamp)

        return self.update_process(process_id, refresh)

    def _process_path(self, process_id: str) -> Path:
        if (
            not process_id
            or process_id.casefold() in {"index", ".", ".."}
            or Path(process_id).name != process_id
        ):
            raise ValueError(f"invalid process_id: {process_id}")
        return self.root / f"{process_id}.json"

    def _lock_path(self, process_id: str) -> Path:
        return self.root / f"{process_id}.lock"


@dataclass(slots=True)
class FileProcessRegistryFactory:
    """Create process registries rooted at a resolved layout."""

    __api_version__ = "process_registry_factory/1.0"

    def create(self, layout: object) -> ProcessRegistryPort:
        processes_dir = getattr(layout, "processes_dir", None)
        if not isinstance(processes_dir, Path):
            raise TypeError("layout must provide a processes_dir Path")
        return FileProcessRegistry(
            processes_dir, legacy_roots=tuple(getattr(layout, "legacy_process_dirs", ()))
        )


def list_processes(layout: object) -> list[Process]:
    """List unambiguous records across canonical and legacy roots."""
    process_roots = getattr(layout, "process_roots", None)
    if not callable(process_roots):
        raise TypeError("layout must provide process_roots()")
    roots = [root for root in process_roots() if isinstance(root, Path)]
    if not roots:
        return []
    return list(FileProcessRegistry(roots[0], legacy_roots=tuple(roots[1:])).list())
