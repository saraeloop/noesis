"""Filesystem-backed process registry."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Sequence
import json
import logging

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


@dataclass(slots=True)
class FileProcessRegistry(ProcessRegistryPort):
    """Store process records as JSON files plus a lightweight index."""

    root: Path
    now: Callable[[], datetime] = _utc_now

    def __post_init__(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def get(self, process_id: str) -> Process | None:
        try:
            raw = self._process_path(process_id).read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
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

    def get_by_name(self, process_name: str) -> Process | None:
        # Match the original sorted rebuild, even for duplicate labels.
        return next((p for p in reversed(self.list()) if p.process_name == process_name), None)

    def list(self) -> Sequence[Process]:
        # An interrupted index publication can leave valid but incomplete JSON.
        # Discover records directly and never repair the cache on a read.
        processes = []
        for path in sorted(self.root.glob("*.json")):
            if path.name == INDEX_FILE_NAME or not path.is_file():
                continue
            try:
                process = self.get(path.stem)
            except ValueError:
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

    def update_process(self, process_id: str, change: Callable[[Process | None], Process]) -> Process:
        """Apply a short lifecycle transition to the latest flat record."""
        path = self._process_path(process_id)
        with file_lock(self._lock_path(process_id)):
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
            processes = self.list()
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
        if not process_id or process_id.casefold() == "index" or Path(process_id).name != process_id:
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
        return FileProcessRegistry(processes_dir)


def list_processes(layout: object) -> list[Process]:
    """Load processes across canonical and legacy roots (canonical wins)."""
    process_roots = getattr(layout, "process_roots", None)
    if not callable(process_roots):
        raise TypeError("layout must provide process_roots()")
    seen: dict[str, Process] = {}
    for root in process_roots():
        if not isinstance(root, Path):
            continue
        registry = FileProcessRegistry(root)
        for process in registry.list():
            if process.process_id not in seen:
                seen[process.process_id] = process
    return list(seen.values())
