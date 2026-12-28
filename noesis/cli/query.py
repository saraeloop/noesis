from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Sequence
import json
import os

from noesis.trace.events import EVENTS_FILE, iter_events as _iter_events
from noesis.trace.summary import SUMMARY_FILE, read_summary as _read_summary
from noesis.trace.schema import EVENTS_SCHEMA_VERSION
from noesis.cli.viewer_time import parse_iso
from noesis.runtime.artifacts.manifest import MANIFEST_FILE_NAME
from noesis.events import _stock_read as _stock_events
from noesis.summary import _stock_read as _stock_summary
from noesis.io import _check_artifact, _check_directory, _episode_dir
from noesis.cli.context import CLIContext

STATE_FILE = "state.json"


def direct_operand(target: str) -> Path | None:
    """Decide before probing CWD. Keep the raw spelling so ./ep_x stays direct."""
    path = Path(target)
    if target[:3].casefold() == "ep_" and path.name == target:
        return None
    return path.expanduser()


@dataclass(frozen=True)
class ViewSource:
    root: Path
    display_path: Path
    identity: os.stat_result


def view_source(target: str, ctx: CLIContext) -> ViewSource | None:
    path = direct_operand(target)
    if path is None:
        root = _episode_dir(target, ctx.episode_layout)
        if root is None:
            return None
        display_path = root
    else:
        if not path.exists():
            return None
        display_path = path if path.is_dir() else path.parent
        # Direct paths can include aliases such as macOS /tmp. Only the
        # explicitly selected directory is trusted, never links within it.
        root = display_path.resolve(strict=True)
    return ViewSource(root, display_path, _check_directory(root))


# A local miss is already known. Only injected readers can supply other evidence.
def remote_summary(ns: Any, context: Any, episode_id: str) -> dict[str, Any]:
    if Path(episode_id).name != episode_id:
        return {}
    reader = ns.summary.read
    return {} if reader is _stock_summary else reader(episode_id, context=context)


def remote_events(ns: Any, context: Any, episode_id: str, *, stream: bool = False) -> Iterator[dict[str, Any]]:
    if Path(episode_id).name != episode_id:
        return iter(())
    reader = ns.events.read
    if reader is _stock_events:
        return iter(())
    return iter(reader(episode_id, context=context, stream=True) if stream else reader(episode_id, context=context))


def episode_events(ctx: CLIContext, episode_id: str) -> Iterator[dict[str, Any]]:
    root = _episode_dir(episode_id, ctx.episode_layout)
    if root is None:
        return remote_events(ctx.ns, ctx.runtime_context, episode_id)
    return iter_events(root)


def read_summary(ep_dir: Path, *, identity: os.stat_result | None = None) -> Optional[Dict[str, Any]]:
    path = _check_artifact(ep_dir, SUMMARY_FILE, identity=identity)
    if not path.exists():
        return None
    summary = _read_summary(ep_dir)
    return summary or None


def read_state(ep_dir: Path, *, identity: os.stat_result | None = None) -> Optional[Dict[str, Any]]:
    path = _check_artifact(ep_dir, STATE_FILE, identity=identity)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def iter_events(ep_dir: Path, *, identity: os.stat_result | None = None) -> Iterator[Dict[str, Any]]:
    _check_artifact(ep_dir, EVENTS_FILE, identity=identity)
    return _iter_events(ep_dir) or iter(())


def read_manifest(ep_dir: Path, *, identity: os.stat_result | None = None) -> Optional[Dict[str, Any]]:
    path = _check_artifact(ep_dir, MANIFEST_FILE_NAME, identity=identity)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def episode_status(
    summary: Optional[Dict[str, Any]],
    state: Optional[Dict[str, Any]],
    events: Optional[Sequence[Dict[str, Any]]],
) -> str:
    for source in (summary, state):
        if isinstance(source, dict):
            status = source.get("status")
            if isinstance(status, str) and status:
                return status.strip().lower()

    if events:
        for event in reversed(events):
            phase = event.get("phase")
            payload = event.get("payload") or {}
            if event.get("event_type") == "run.resume":
                return "unknown"
            if event.get("event_type") == "run.interrupt":
                return "interrupted"
            if phase == "error":
                return "error"
            if phase == "terminate":
                status = payload.get("status")
                if isinstance(status, str) and status:
                    return status.strip().lower()

    metrics = (summary or {}).get("metrics", {}) if isinstance(summary, dict) else {}
    if not summary:
        return "unknown"
    success = metrics.get("success") if isinstance(metrics, dict) else None
    if success == 0:
        return "error"
    return "ok"


def status_label(status: str, *, governance_mode: Optional[str] = None) -> str:
    normalized = status.lower()
    if normalized == "vetoed":
        return "VETOED"
    if normalized == "error":
        return "ERROR"
    if normalized == "ok":
        if governance_mode == "audit":
            return "AUDIT"
        return "SUCCESS"
    return normalized.upper()


def duration_seconds(
    summary: Optional[Dict[str, Any]],
    events: Optional[Sequence[Dict[str, Any]]],
) -> Optional[float]:
    if isinstance(summary, dict):
        duration = summary.get("duration_sec")
        if isinstance(duration, (int, float)):
            return float(duration)

    if not events:
        return None
    timestamps = []
    for event in events:
        ts = event.get("timestamp")
        dt = parse_iso(ts) if isinstance(ts, str) else None
        if dt is not None:
            timestamps.append(dt)
    if len(timestamps) >= 2:
        delta = (max(timestamps) - min(timestamps)).total_seconds()
        return max(0.0, float(delta))
    return None


def phase_latencies_ms(
    summary: Optional[Dict[str, Any]],
    events: Optional[Sequence[Dict[str, Any]]],
) -> Dict[str, int]:
    insight = (summary or {}).get("insight", {}) if isinstance(summary, dict) else {}
    insight_metrics = insight.get("metrics", {}) if isinstance(insight, dict) else {}
    phase_ms = insight_metrics.get("phase_ms")
    if isinstance(phase_ms, dict):
        return {phase: int(round(value)) for phase, value in phase_ms.items() if isinstance(value, (int, float))}

    totals: Dict[str, float] = {}
    for event in events or []:
        metrics = event.get("metrics") or {}
        duration = metrics.get("duration_ms")
        if not isinstance(duration, (int, float)):
            continue
        phase = event.get("phase")
        if not isinstance(phase, str) or not phase:
            continue
        totals[phase] = totals.get(phase, 0.0) + float(duration)
    return {phase: int(round(value)) for phase, value in totals.items()}


def schema_label(summary: Optional[Dict[str, Any]]) -> str:
    summary_version = "unknown"
    if isinstance(summary, dict):
        candidate = summary.get("schema_version")
        if isinstance(candidate, str) and candidate:
            summary_version = candidate
    return f"s/{summary_version} e/{EVENTS_SCHEMA_VERSION}"
