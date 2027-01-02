"""Read terminal evidence without consulting the current writer or mutable registry."""
from __future__ import annotations

import json
import os
from functools import lru_cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from noesis.cli.evidence_validation import provenance_issues, validate_evidence
from noesis.cli.query import episode_status, iter_events, read_state, read_summary
from noesis.cli.viewer_time import parse_iso
from noesis.io import _check_artifact
from noesis.trace.events import EVENTS_FILE, EventLogIntegrityError
from noesis.trace.schema import EVENTS_SCHEMA_VERSION, events_schema_path, schema_path


@lru_cache(maxsize=3)
def _summary_validator(version: str) -> Draft202012Validator:
    resource = files("noesis.trace.schemas") / "summary" / f"{version}.json"
    return Draft202012Validator(json.loads(resource.read_bytes()))


def summary_issues(summary: dict[str, Any]) -> list[str]:
    version = summary.get("schema_version")
    if version not in ("1.2.0", "1.3.0", "2.0.0"):
        return [f"summary.json unsupported or missing schema_version={version!r}"]
    issues = [
        _format_issue("summary.json", f"summary/{version}", _jsonschema_pointer(error), error.message)
        for error in _summary_validator(version).iter_errors(summary)
    ]
    if issues or version == "1.2.0":
        return issues
    for key in ("act_count", "veto_count"):
        if key in summary["metrics"] and type(summary["metrics"][key]) is not int:
            issues.append(f"summary.json invalid integer {key}")
    if summary["outcome"] == "vetoed":
        flags = summary.get("flags", {})
        if (summary["adapter_result"] != "skipped" or summary["metrics"].get("success")
                or summary["metrics"].get("act_count", 0) != 0 or summary.get("status", "vetoed") != "vetoed"
                or not isinstance(flags, dict) or flags.get("governance_mode", "enforce") != "enforce"):
            issues.append("summary.json vetoed outcome conflicts with execution")
    verification = summary["verification"]
    assertions = verification["assertions"]
    passed = verification["passed"]
    if verification["provided"]:
        if assertions:
            if passed != all(item["passed"] for item in assertions) or verification.get("error"):
                issues.append("summary.json verification disagrees with assertions")
        elif passed is not None or not verification.get("error"):
            issues.append("summary.json missing assertion results or verification error")
    elif assertions or passed is not None or verification.get("error"):
        issues.append("summary.json unexpected results without verification")
    return issues


def read_terminal(
    summary: dict[str, Any],
    events: Sequence[dict[str, Any]],
    *,
    state: dict[str, Any] | None = None,
    final: dict[str, Any] | None = None,
    ep_dir: Path | None = None,
    identity: os.stat_result | None = None,
    episode_id: str | None = None,
    validate: bool = False,
    schema_override: str | None = None,
) -> tuple[str, list[str]]:
    """Resolve the display status. A summary-only read cannot establish a legacy veto."""
    status = episode_status(summary, state, events)
    version = summary.get("schema_version")
    explicit = version == "2.0.0" and summary.get("outcome") == "vetoed"
    legacy = version == "1.3.0" and summary.get("outcome") == "error" and summary.get("adapter_result") == "skipped"
    if not (validate or legacy or summary.get("outcome") == "vetoed" or status == "vetoed"
            or (summary and version not in ("1.2.0", "1.3.0", "2.0.0"))):
        return status, []

    issues: list[str] = []
    if episode_id and summary and summary.get("episode_id") != episode_id:
        issues.append("summary.json episode_id mismatch")
    if ep_dir is not None:
        final_path = _check_artifact(ep_dir, "final.json", identity=identity)
        if _check_artifact(ep_dir, "state.json", identity=identity).exists() and not isinstance(state, dict):
            issues.append("state.json invalid")
        if final_path.exists():
            try:
                final = json.loads(final_path.read_bytes())
            except ValueError:
                final = None
            if not isinstance(final, dict):
                issues.append("final.json invalid")
        if _check_artifact(ep_dir, "manifest.json", identity=identity).exists() or final_path.exists():
            if state is None:
                issues.append("state.json missing")
            if final is None:
                issues.append("final.json missing")
    summary_only = not events and state is None and final is None and (
        ep_dir is None or not _check_artifact(ep_dir, EVENTS_FILE, identity=identity).exists()
    )
    if summary_only:
        issues.extend(summary_issues(summary))
        issues.extend(provenance_issues(summary, None, None))
        if schema_override and schema_override != version:
            issues.append(f"summary.json schema_version does not match requested {schema_override}")
    elif not issues:
        issues.extend(_evidence_issues(
            summary, events, schema_override=schema_override, state=state, final=final,
        ))
    if version == "1.2.0":
        # This generation recorded status directly and had no adapter/verification contract.
        if validate and not events:
            has_log = ep_dir is not None and _check_artifact(ep_dir, EVENTS_FILE, identity=identity).is_file()
            issues.append("events.jsonl is empty" if has_log else "events.jsonl missing")
        if status == "vetoed" and summary.get("status") != "vetoed":
            status = "unknown"
        return status, issues
    # Old status fields and counters are not evidence of the terminal attempt.
    terminated_veto = not issues and any(
        event.get("phase") == "terminate" and event["payload"].get("status") == "vetoed" for event in events
    )
    if not issues and (explicit or (legacy and terminated_veto)):
        status = "vetoed"
    elif status == "vetoed" or summary.get("outcome") in ("error", "vetoed"):
        status = "error"
    if summary_only and validate:
        issues.append("events.jsonl missing")
    # Requested diagnostics must not change ordinary veto corroboration.
    if validate and not issues:
        issues.extend(_lineage_issues(events))
    return status, issues


def display_row(root: Path, identity: os.stat_result, row: dict[str, Any]) -> dict[str, Any]:
    """Corroborate potential vetoes only in the bundle that supplied this row."""
    status_hint = str(row.get("status")).strip().lower()
    if row.get("outcome") not in ("error", "vetoed") and status_hint not in ("vetoed", "veto"):
        return row
    episode = row.get("episode_id")
    status = "error"
    if isinstance(episode, str) and episode.startswith("ep_") and root.name == episode:
        try:
            summary = read_summary(root, identity=identity)
            if (summary and summary.get("outcome") == row.get("outcome")
                    and summary.get("process") == row.get("process")
                    and (row.get("process") is None or not provenance_issues(row, None, None))):
                status, _ = read_terminal(
                    summary, list(iter_events(root, identity=identity)), ep_dir=root, identity=identity,
                    state=read_state(root, identity=identity), episode_id=episode,
                )
        except (EventLogIntegrityError, OSError, ValueError, TypeError, KeyError, AttributeError):
            # A damaged episode must not prevent browsing the others. View reports details.
            status = "error"
    return {**row, "status": status}


def validate_payloads(
    summary: Dict[str, Any],
    events: Sequence[Dict[str, Any]],
    *,
    validate: bool,
    schema_override: Optional[str],
    state: dict[str, Any] | None = None,
    final: dict[str, Any] | None = None,
) -> List[str]:
    if not validate:
        return []
    issues = _evidence_issues(summary, events, schema_override=schema_override, state=state, final=final)
    if not issues and summary.get("schema_version") != "1.2.0":
        issues.extend(_lineage_issues(events))
    return issues


def _lineage_issues(events: Sequence[dict[str, Any]]) -> list[str]:
    from noesis.diagnostics.invariants import _check_action_candidate_invariants

    findings = _check_action_candidate_invariants(events, reader=True)
    if not findings:
        return []
    # Veto hook failures are attributed to the decision anchoring the chain.
    lines = {event["id"]: line for line, event in enumerate(events, 1)}
    return [f"events.jsonl: line {lines[item.event_id]} lineage: {item.detail}" for item in findings]


def _evidence_issues(
    summary: dict[str, Any],
    events: Sequence[dict[str, Any]],
    *,
    schema_override: str | None,
    state: dict[str, Any] | None,
    final: dict[str, Any] | None,
) -> list[str]:
    paused = not summary and any(e.get("event_type") == "run.interrupt" for e in events)
    issues = [] if paused else summary_issues(summary)
    if schema_override and schema_override != summary.get("schema_version"):
        issues.append(f"summary.json schema_version does not match requested {schema_override}")
    issues.extend(provenance_issues(summary, state, final))
    issues.extend(_validate_events(events, "events.jsonl"))
    if issues or summary.get("schema_version") == "1.2.0":
        return issues
    if not paused:
        for key in ("plan_adherence", "veto_count", "tool_coverage", "success"):
            if key not in summary["metrics"]:
                issues.append(f"summary.json missing $.metrics.{key}")
    issues.extend(validate_evidence(summary, events, state=state, final=final))
    return issues


def _format_issue(file_label: str, schema_label: str, pointer: str, message: str, line: Optional[int] = None) -> str:
    location = file_label
    if line is not None:
        location = f"{location}: line {line}"
    return f"{location} schema:{schema_label} -> {pointer} {message}"


@lru_cache(maxsize=1)
def _events_schema() -> Dict[str, Any]:
    path = Path(events_schema_path())
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_events(events: Iterable[Dict[str, Any]], file_label: str) -> List[str]:
    issues: List[str] = []
    schema_label = f"events/{EVENTS_SCHEMA_VERSION}"
    validator = Draft202012Validator(_events_schema())
    governance = Draft202012Validator(json.loads(Path(schema_path("governance")).read_text(encoding="utf-8")))
    for index, event in enumerate(events, start=1):
        timestamp = parse_iso(event.get("timestamp", ""))
        if timestamp is None or timestamp.tzinfo is None:
            issues.append(_format_issue(file_label, schema_label, "$.timestamp", "invalid date-time", line=index))
        if event.get("phase") == "governance":
            payload = event.get("payload")
            for error in governance.iter_errors(payload):
                pointer = "$.payload" + _jsonschema_pointer(error)[1:]
                issues.append(_format_issue(file_label, "governance", pointer, error.message, line=index))
            if isinstance(payload, dict):
                for key in ("decision_id", "governance_id", "rule_id", "policy_id"):
                    if not str(payload.get(key, "")).strip():
                        issues.append(_format_issue(file_label, "governance", f"$.payload.{key}", "empty", line=index))
        for error in validator.iter_errors(event):
            pointer = _jsonschema_pointer(error)
            issues.append(_format_issue(file_label, schema_label, pointer, error.message, line=index))
    return issues


def _jsonschema_pointer(error: Exception) -> str:
    path = getattr(error, "absolute_path", ())
    pointer = "$"
    for item in path:
        if isinstance(item, int):
            pointer += f"[{item}]"
        else:
            pointer += f".{item}"
    return pointer
