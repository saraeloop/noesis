"""Use-case helpers for process registration and lifecycle updates."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Callable

from noesis.domain.process import Process, ProcessIdentity, ProcessKind, ProcessStatus
from noesis.interfaces.process import ProcessRegistryPort
from noesis.runtime.utils import now as now_str, parse_iso8601

__all__ = ["ProcessRegistryService", "STALE_TTL_SECONDS", "derive_liveness_status"]

STALE_TTL_SECONDS = 300


def _utc_now() -> datetime:
    parsed = parse_iso8601(now_str())
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc)


def derive_liveness_status(
    process: Process,
    *,
    now: datetime,
    stale_ttl: timedelta,
) -> ProcessStatus:
    if process.status in {"idle", "error"}:
        return process.status
    delta = now - process.last_heartbeat_at
    if delta > stale_ttl:
        return "stale"
    return "running"


def _owns_run(process: Process, run_id: str, run_index: int | None) -> bool:
    return process.active_run_id == run_id and (run_index is None or process.run_index == run_index)


@dataclass(slots=True)
class ProcessRegistryService:
    """Coordinate process registry updates without leaking persistence details."""

    registry: ProcessRegistryPort
    now: Callable[[], datetime] = _utc_now

    def get_or_create(self, identity: ProcessIdentity, *, kind: ProcessKind = "oneshot") -> Process:
        def create(existing: Process | None) -> Process:
            if existing is not None:
                if existing.process_name != identity.process_name:
                    raise ValueError(f"process name mismatch: {identity.process_id}")
                return existing
            timestamp = self.now()
            return Process(
                process_id=identity.process_id,
                process_name=identity.process_name,
                kind=kind,
                created_at=timestamp,
                last_seen_at=timestamp,
                last_heartbeat_at=timestamp,
                updated_at=timestamp,
            )

        return self._update(identity.process_id, create)

    def _update(self, process_id: str, change: Callable[[Process | None], Process]) -> Process:
        # Preserve process_registry/1.0 implementations with get/upsert only.
        update = getattr(self.registry, "update_process", None)
        if callable(update):
            return update(process_id, change)
        current = self.registry.get(process_id)
        updated = change(current)
        if updated is current:
            return updated
        self.registry.upsert(updated)
        # An intervening allocation or completion may have won the write.
        return self._require(process_id)

    def start_run(self, process_id: str, *, run_id: str) -> Process:
        process = self._require(process_id)
        return self.registry.allocate_run(
            process_id=process.process_id,
            process_name=process.process_name,
            kind=process.kind,
            run_id=run_id,
        )

    def end_run(
        self,
        process_id: str,
        *,
        run_id: str,
        outcome: str | None,
        run_index: int | None = None,
        status: ProcessStatus = "idle",
    ) -> Process:
        def finish(process: Process | None) -> Process:
            if process is None:
                raise KeyError(f"unknown process_id: {process_id}")
            if not _owns_run(process, run_id, run_index):
                return process
            timestamp = self.now()
            return replace(
                process,
                last_seen_at=timestamp,
                last_heartbeat_at=timestamp,
                updated_at=timestamp,
                active_run_id=None,
                last_run_outcome=outcome,
                status=status,
            )

        return self._update(process_id, finish)

    def allocate_run(
        self, identity: ProcessIdentity, *, run_id: str, kind: ProcessKind = "oneshot"
    ) -> Process:
        return self.registry.allocate_run(
            process_id=identity.process_id,
            process_name=identity.process_name,
            kind=kind,
            run_id=run_id,
        )

    def heartbeat(
        self, process_id: str, *, run_id: str | None = None, run_index: int | None = None
    ) -> Process:
        if run_id is None:
            return self.registry.heartbeat(process_id)

        def refresh(process: Process | None) -> Process:
            if process is None:
                raise KeyError(f"unknown process_id: {process_id}")
            if not _owns_run(process, run_id, run_index):
                return process
            timestamp = self.now()
            return replace(process, last_seen_at=timestamp, last_heartbeat_at=timestamp, updated_at=timestamp)

        update = getattr(self.registry, "update_process", None)
        if callable(update):
            return update(process_id, refresh)
        # Older adapters own their heartbeat side effects and synchronization.
        current = self._require(process_id)
        if not _owns_run(current, run_id, run_index):
            return current
        return self.registry.heartbeat(process_id)

    def liveness_status(
        self, process: Process, *, stale_ttl_seconds: int = STALE_TTL_SECONDS
    ) -> ProcessStatus:
        return derive_liveness_status(
            process,
            now=self.now(),
            stale_ttl=timedelta(seconds=stale_ttl_seconds),
        )

    def _require(self, process_id: str) -> Process:
        process = self.registry.get(process_id)
        if process is None:
            raise KeyError(f"unknown process_id: {process_id}")
        return process
