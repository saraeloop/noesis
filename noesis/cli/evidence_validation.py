"""Semantic checks on runtime evidence. Manifest verification is separate."""

from __future__ import annotations

from typing import Any, Sequence

from noesis.usecases.direction_handoff import recorded_handoff
from noesis.usecases.finalization import map_outcome_to_final_contract
from noesis.usecases.verification_evaluator import compute_outcome


def _review_issues(events: Sequence[dict[str, Any]]) -> list[str]:
    """Follow the public prepared draft across interruptions, one decision per attempt."""
    issues = []
    pending = approved = started = None
    completed = denied = False
    for event in events:
        if event.get("event_type") == "run.resume":
            approved = started = None
            completed = denied = False
        if event["phase"] != "tool":
            if event["phase"] == "act" and pending and not completed:
                issues.append("events.jsonl prepared act lacks an execution result")
            continue
        payload = event["payload"]
        name = payload.get("event_name")
        if name == "tool.approval.pending":
            pending = payload if payload.get("review_fingerprint") else None
            continue
        if name == "tool.authz.denied" and payload.get("dispatched") is False:
            denied = True
            continue
        if name not in ("tool.approved", "tool.execution.started", "tool.execution.succeeded", "tool.execution.failed"):
            continue
        if not (payload.get("review_fingerprint") or (pending and pending.get("review_fingerprint"))):
            continue  # Internal tools can operate without a public review.
        if not pending or any(
            not payload.get(key) or payload[key] != pending.get(key)
            for key in ("request_id", "draft_id", "review_fingerprint")
        ):
            issues.append(f"{name} disagrees with pending review")
        if denied or completed:
            issues.append(f"{name} after denial or completion")
        if name == "tool.approved":
            approved = event
            if not payload.get("decision_id") or not payload.get("approver_id"):
                issues.append("tool.approved missing decision or reviewer")
            continue
        if not approved or payload.get("decision_id") != approved["payload"].get("decision_id"):
            issues.append(f"{name} lacks a matching approval")
        if name == "tool.execution.started":
            if not approved or event.get("caused_by") != approved["id"]:
                issues.append("tool.execution.started lacks causal approval")
            if pending and payload.get("candidate_id") != pending.get("candidate_id"):
                issues.append("tool.execution.started candidate mismatch")
            started = event
        else:
            if not started or event.get("caused_by") != started["id"]:
                issues.append(f"{name} lacks causal start")
            if name == "tool.execution.succeeded" and payload.get("exit_code") != 0:
                issues.append("successful subprocess missing zero exit code")
            completed = True
    return issues


def _handoff_issue(
    prior: Sequence[dict[str, Any]], act: dict[str, Any], episode: str,
) -> str | None:
    """Check references against the guidance available to this invocation."""
    receipt = act["payload"]["x-direction-handoff"]
    # The event schema validates placement, keys and types before this pass.
    prefix = prior
    start = 0
    for index, event in enumerate(prior):
        if event.get("event_type") != "run.resume":
            continue
        offset = event["payload"].get("event_offset")
        checkpoint_id = event["payload"].get("checkpoint_id")
        if type(offset) is not int or not start < offset < index:
            return "missing checkpoint prefix"
        start = index + 1
        checkpoint = prior[offset]
        parent = prior[offset - 1]["id"]
        if (not isinstance(checkpoint_id, str) or not checkpoint_id.strip()
                or checkpoint.get("event_type") != "run.checkpoint"
                or checkpoint["payload"].get("checkpoint_id") != checkpoint_id
                or checkpoint["payload"].get("event_offset") != offset
                or checkpoint.get("caused_by") != parent
                or event.get("caused_by") not in (prior[index - 1]["id"], parent)):
            return "checkpoint prefix mismatch"
        prefix = prior[:offset]

    # A historical source is never the execution parent of a resumed Act.
    attempt = prior[start:]
    decision = next((e for e in reversed(attempt) if e["phase"] == "governance"), None)
    if decision and act.get("caused_by") != decision["id"]:
        return "act bypasses the governance event"
    if start:
        parent = act.get("caused_by")
        for event in reversed(attempt):
            if event["id"] == parent:
                parent = event.get("caused_by")
        if parent != prior[start - 1]["id"]:
            return "act does not descend from resume"
    if receipt.get("delivered") is False:
        return None  # Early builds never offered guidance on resume.
    expected = recorded_handoff(prefix, episode)
    if receipt.get("offered") is False:
        return "available guidance missing from offer" if expected else None
    refs = {key: value for key, value in receipt.items() if key.endswith("_event_id")}
    if expected is None or refs != expected.references():
        return "source references disagree with the applied plan and assessment"
    return None


def provenance_issues(
    summary: dict[str, Any], state: dict[str, Any] | None, final: dict[str, Any] | None,
) -> list[str]:
    """Compare only episode-local identities. The registry may describe a newer run."""
    identities: dict[str, Any] = {"run_id": summary.get("episode_id")}
    issues = []
    for label, artifact in (("summary", summary), ("state", state), ("final", final)):
        if artifact is None:
            continue
        process = artifact if label == "final" else artifact.get("process", {})
        if not isinstance(process, dict):
            issues.append(f"{label}.json invalid process")
            continue
        for key in ("id", "run_index", "run_id"):
            field = "process_id" if label == "final" and key == "id" else key
            if field not in process:
                continue
            value = process[field]
            if key == "run_index":
                valid = type(value) is int and value > 0
            else:
                valid = isinstance(value, str) and bool(value.strip())
            if not valid or identities.setdefault(key, value) != value:
                issues.append(f"{label}.json invalid or conflicting process {key}")
    return issues


def validate_evidence(
    summary: dict[str, Any],
    events: Sequence[dict[str, Any]],
    *,
    state: dict[str, Any] | None = None,
    final: dict[str, Any] | None = None,
) -> list[str]:
    if not events:
        return ["events.jsonl is empty"]
    issues = _review_issues(events)
    if state is not None and (
        not isinstance(state.get("episode"), dict) or not isinstance(state.get("outcomes"), dict)
    ):
        return [*issues, "state.json invalid episode or outcomes"]
    if not isinstance(summary.get("flags", {}), dict):
        return [*issues, "summary.json invalid flags"]
    if events[0]["phase"] != "start" or not any(e["phase"] == "plan" for e in events):
        issues.append("events.jsonl missing initial start or plan")
    episode = summary.get("episode_id", events[0].get("episode_id"))
    flags = summary.get("flags") or {}
    candidate = None
    governance = None
    blocked = failed_closed = acted = paused = evaluation_error = False
    execution = terminal = act_outcome = None
    pending_dispatch = False
    seen: set[str] = set()
    for line, event in enumerate(events, 1):
        where = f"events.jsonl: line {line}"
        if event.get("episode_id") != episode:
            issues.append(f"{where} episode_id mismatch")
        phase, payload = event["phase"], event["payload"]
        if event.get("caused_by") and event["caused_by"] not in seen:
            issues.append(f"{where} missing preceding causal parent")
        if not event["id"].strip() or event["id"] in seen:
            issues.append(f"{where} missing or duplicate event identity")
        seen.add(event["id"])
        if phase == "runtime" and event.get("event_type") == "run.resume":
            if terminal or pending_dispatch:
                issues.append(f"{where} invalid resume after termination or unresolved dispatch")
            candidate = None
            governance = None
            blocked = failed_closed = acted = paused = evaluation_error = False
            act_outcome = execution = None
        elif phase == "runtime" and event.get("event_type") in ("run.interrupt", "run.checkpoint"):
            if terminal:
                issues.append(f"{where} interruption or checkpoint after termination")
            if event.get("event_type") == "run.interrupt":
                paused = True
        elif phase == "action_candidate":
            candidate = payload.get("action_candidate_id")
        elif phase == "governance":
            if terminal or blocked or failed_closed or paused:
                issues.append(f"{where} governance after terminal decision or interrupt")
            if acted:
                issues.append(f"{where} governance must precede act")
            governance = payload
            evaluation_error |= payload.get("error") is not None
            failed_closed = (
                payload.get("error") is not None
                and payload["mode"] == "enforce"
                and payload["failure_policy"] == "fail_closed"
            )
            if not candidate:
                issues.append(f"{where} governance requires a preceding action_candidate")
            veto = payload["decision"] == "veto" and payload["mode"] == "enforce" and payload.get("error") is None
            if payload["enforced"] != veto:
                issues.append(f"{where} governance.enforced conflicts with decision and mode")
            blocked = blocked or veto
        elif phase == "act":
            if "x-direction-handoff" in payload:
                issue = _handoff_issue(events[:line - 1], event, event["episode_id"])
                if issue:
                    issues.append(f"{where} x-direction-handoff {issue}")
            acted = True
            if blocked or failed_closed or paused or terminal:
                issues.append(f"{where} act after block, interrupt or termination")
            if payload.get("action_candidate_id") and payload["action_candidate_id"] != candidate:
                issues.append(f"{where} act candidate mismatch")
            if payload.get("synthetic"):
                act_outcome = payload.get("outcome")
                if not act_outcome:
                    issues.append(f"{where} missing act outcome")
        elif phase == "insight" and terminal:
            insight = payload.get("metrics", {})
            if not isinstance(insight, dict):
                issues.append(f"{where} invalid insight metrics")
                continue
            if terminal == "vetoed":
                metrics = summary.get("metrics", {})
                for key in ("act_count", "veto_count"):
                    if key in insight and (
                        type(insight[key]) is not int or (key in metrics and insight[key] != metrics[key])
                    ):
                        issues.append(f"{where} insight {key} disagrees with summary")
            success = insight.get("success")
            if success is not None and success != (terminal == "ok"):
                issues.append(f"{where} insight disagrees with termination")
        elif phase == "tool":
            name = payload.get("event_name")
            if name == "tool.execution.started":
                if blocked or failed_closed or paused or terminal:
                    issues.append(f"{where} dispatch intent after block, interrupt or termination")
                pending_dispatch = True
            if name == "tool.authz.denied" and payload.get("dispatched") is False:
                pending_dispatch = False
            if name in ("tool.execution.failed", "tool.execution.succeeded", "tool.replayed"):
                if blocked or failed_closed or paused or terminal:
                    issues.append(f"{where} tool result after block, interrupt or termination")
                pending_dispatch = False
                execution = "error" if name == "tool.execution.failed" else "ok"
                if "status" in payload and payload["status"] != name.split(".")[-1]:
                    issues.append(f"{where} tool status disagrees with event name")
                if "exit_code" in payload and (payload["exit_code"] == 0) != (execution == "ok"):
                    issues.append(f"{where} tool exit code conflicts with execution result")
        elif event.get("event_type") == "run.state_projection" and terminal:
            projection = payload.get("outcomes", {})
            if (not isinstance(projection, dict) or projection.get("status", terminal) != terminal
                    or payload.get("status", terminal) != terminal):
                issues.append(f"{where} state projection disagrees with termination")
        elif phase == "terminate":
            if terminal or paused:
                issues.append(f"{where} unexpected termination")
            terminal = payload.get("status")

    if pending_dispatch:
        issues.append("events.jsonl missing execution result or authorization rejection")
    if state is not None and state.get("episode", {}).get("id") != episode:
        issues.append("state.json episode mismatch")
    if failed_closed and terminal != "error":
        issues.append("fail-closed governance failure requires error termination")
    if paused and terminal is None and not summary and final is None:
        if state is not None and state.get("outcomes", {}).get("status") != "partial":
            issues.append("state.json must be partial during interruption")
        return issues
    if terminal not in ("vetoed", "ok", "error", "aborted"):
        return [*issues, "events.jsonl missing or invalid termination"]
    if blocked != (terminal == "vetoed"):
        issues.append("governance veto and terminate.status disagree")
    if terminal == "vetoed":
        if evaluation_error:
            issues.append("governance evaluation error conflicts with veto")
        if summary.get("status", terminal) != terminal:
            issues.append("summary.json status disagrees with veto")
        if state and state.get("outcomes", {}).get("actions"):
            issues.append("state.json records actions despite veto")
        if summary.get("metrics", {}).get("act_count", 0) != 0:
            issues.append("summary.json records actions despite veto")
    if governance is not None:
        for key in ("mode", "failure_policy"):
            if flags.get("governance_" + key) != governance[key]:
                issues.append(f"summary.json governance {key} disagrees with final evaluation")
    if flags.get("governance_mode") in ("audit", "enforce") and not governance and (
        candidate or acted or terminal == "ok"
    ):
        issues.append("events.jsonl missing governance decision")
    if terminal == "ok" and not acted:
        issues.append("events.jsonl missing act for successful execution")
    if act_outcome is not None and act_outcome != terminal:
        issues.append("act.outcome and terminate.status disagree")
    if execution and (execution != terminal or execution != act_outcome):
        issues.append("tool result disagrees with act or terminate")
    if state is not None:
        if state.get("outcomes", {}).get("status") != terminal:
            issues.append("state.json episode or outcome disagrees with events")
        if execution:
            for action in state.get("outcomes", {}).get("actions", []):
                if action.get("x-tool_draft_id") and action.get("result_status") not in (
                    ("succeeded", "replayed") if execution == "ok" else ("failed",)
                ):
                    issues.append("state.json action disagrees with tool result")
    adapter = summary.get("adapter_result")
    verification = summary.get("verification")
    if adapter not in ("success", "error", "skipped") or not isinstance(verification, dict):
        return [*issues, "summary.json invalid adapter_result or verification"]
    if (terminal == "ok") != (adapter == "success") or (acted and adapter == "skipped") or (
        terminal == "vetoed" and adapter != "skipped"
    ):
        issues.append("summary.json adapter_result disagrees with execution")
    if type(verification.get("provided")) is not bool or (
        verification.get("passed") is not None and type(verification["passed"]) is not bool
    ):
        issues.append("summary.json invalid verification booleans")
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
    expected_outcome = "vetoed" if terminal == "vetoed" and summary.get("schema_version") == "2.0.0" else outcome
    if summary.get("outcome") != expected_outcome:
        issues.append("summary.json outcome disagrees with execution or verification")
    if final is not None:
        expected = map_outcome_to_final_contract(outcome=outcome, terminal_status=terminal)
        if final.get("episode_id") != episode or (final.get("outcome"), final.get("verification_status")) != expected:
            issues.append("final.json disagrees with execution or verification")
    return issues
