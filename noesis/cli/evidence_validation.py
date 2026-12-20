"""Semantic checks on runtime evidence. Manifest verification is separate."""

from __future__ import annotations

from typing import Any, Sequence

from noesis.usecases.finalization import map_outcome_to_final_contract
from noesis.usecases.verification_evaluator import compute_outcome


def validate_evidence(
    summary: dict[str, Any],
    events: Sequence[dict[str, Any]],
    *,
    state: dict[str, Any] | None = None,
    final: dict[str, Any] | None = None,
) -> list[str]:
    if not events:
        return ["events.jsonl is empty"]
    issues: list[str] = []
    episode = summary.get("episode_id", events[0].get("episode_id"))
    candidate = None
    governed = blocked = acted = paused = False
    execution = terminal = act_outcome = None
    pending_dispatch = False
    for line, event in enumerate(events, 1):
        where = f"events.jsonl: line {line}"
        if event.get("episode_id") != episode:
            issues.append(f"{where} episode_id mismatch")
        phase, payload = event["phase"], event["payload"]
        if phase == "runtime" and event.get("event_type") == "run.resume":
            if terminal or pending_dispatch:
                issues.append(f"{where} invalid resume after termination or unresolved dispatch")
            candidate = None
            governed = blocked = acted = paused = False
            act_outcome = execution = None
        elif phase == "runtime" and event.get("event_type") == "run.interrupt":
            paused = True
        elif phase == "action_candidate":
            candidate = payload.get("action_candidate_id")
        elif phase == "governance":
            if acted:
                issues.append(f"{where} governance must precede act")
            governed = True
            if not candidate:
                issues.append(f"{where} governance requires a preceding action_candidate")
            veto = payload["decision"] == "veto" and payload["mode"] == "enforce" and payload.get("error") is None
            if payload["enforced"] != veto:
                issues.append(f"{where} governance.enforced conflicts with decision and mode")
            blocked = blocked or veto
        elif phase == "act":
            acted = True
            if blocked or paused or terminal:
                issues.append(f"{where} act after veto, interrupt or termination")
            if payload.get("action_candidate_id") and payload["action_candidate_id"] != candidate:
                issues.append(f"{where} act candidate mismatch")
            if payload.get("synthetic"):
                act_outcome = payload.get("outcome")
        elif phase == "tool":
            name = payload.get("event_name")
            if name == "tool.execution.started":
                if blocked or paused or terminal:
                    issues.append(f"{where} dispatch intent after veto, interrupt or termination")
                pending_dispatch = True
            if name == "tool.authz.denied" and payload.get("dispatched") is False:
                pending_dispatch = False
            if name in ("tool.execution.failed", "tool.execution.succeeded", "tool.replayed"):
                if blocked or paused or terminal:
                    issues.append(f"{where} tool result after veto, interrupt or termination")
                pending_dispatch = False
                execution = "error" if name == "tool.execution.failed" else "ok"
                if "exit_code" in payload and (payload["exit_code"] == 0) != (execution == "ok"):
                    issues.append(f"{where} tool exit code conflicts with execution result")
        elif phase == "terminate":
            if terminal or paused:
                issues.append(f"{where} unexpected termination")
            terminal = payload.get("status")

    if pending_dispatch:
        issues.append("events.jsonl missing execution result or authorization rejection")
    if paused and terminal is None and not summary and final is None:
        if state is not None and state.get("outcomes", {}).get("status") != "partial":
            issues.append("state.json must be partial during interruption")
        return issues
    if terminal not in ("vetoed", "ok", "error", "aborted"):
        return [*issues, "events.jsonl missing or invalid termination"]
    if blocked != (terminal == "vetoed"):
        issues.append("governance veto and terminate.status disagree")
    if (summary.get("flags") or {}).get("governance_mode") in ("audit", "enforce") and not governed and (
        acted or terminal == "ok"
    ):
        issues.append("events.jsonl missing governance decision")
    if terminal == "ok" and not acted:
        issues.append("events.jsonl missing act for successful execution")
    if act_outcome is not None and act_outcome != terminal:
        issues.append("act.outcome and terminate.status disagree")
    if execution and (execution != terminal or execution != act_outcome):
        issues.append("tool result disagrees with act or terminate")
    if state is not None:
        if state.get("episode", {}).get("id") != episode or state.get("outcomes", {}).get("status") != terminal:
            issues.append("state.json episode or outcome disagrees with events")
    adapter = summary.get("adapter_result")
    verification = summary.get("verification") or {}
    if adapter not in ("success", "error", "skipped") or not isinstance(verification, dict):
        return [*issues, "summary.json invalid adapter_result or verification"]
    if (terminal == "ok") != (adapter == "success") or (acted and adapter == "skipped") or (
        terminal == "vetoed" and adapter != "skipped"
    ):
        issues.append("summary.json adapter_result disagrees with execution")
    try:
        outcome = compute_outcome(
            adapter_result=adapter, verification_provided=verification.get("provided", False),
            verification_passed=verification.get("passed"),
        )
    except ValueError as exc:
        return [*issues, f"summary.json invalid verification: {exc}"]
    metrics = summary.get("metrics", {})
    if isinstance(metrics, dict) and metrics.get("success") != (terminal == "ok"):
        issues.append("summary.json metrics.success disagrees with execution")
    if summary.get("outcome") != outcome:
        issues.append("summary.json outcome disagrees with execution or verification")
    if final is not None:
        expected = map_outcome_to_final_contract(outcome=outcome, terminal_status=terminal)
        if final.get("episode_id") != episode or (final.get("outcome"), final.get("verification_status")) != expected:
            issues.append("final.json disagrees with execution or verification")
    return issues
