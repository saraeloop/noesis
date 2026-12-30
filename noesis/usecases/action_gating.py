"""
Pre-act action gating use case.

Evaluates a pending action candidate against governance policy, emits trace
events, and returns a decision suitable for side-effectful adapters.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Dict, Literal, Sequence
from uuid import UUID
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError

from noesis.domain.action_candidates import ActionCandidate
from noesis.domain.tool_contract import REDACTED_VALUE
from noesis.domain.faculties.governance import (
    GovernanceDecision,
    GovernanceFailurePolicy,
    GovernanceMode,
    GovernanceResult,
    PreActGovernor,
    with_governance_context,
)
from noesis.domain.faculties.direction import PlannerDirective, DirectiveStatus
from noesis.domain.planner.interfaces import EventBus
from noesis.domain.state import PlanStep
from noesis.diagnostics.validators import is_valid_sha256_state_hash
from noesis.runtime.artifacts.ids import action_candidate_uuid, directive_uuid, governance_uuid
from noesis.usecases.actuation.evidence import project_payload


@dataclass(frozen=True, slots=True)
class ActionGateResult:
    """Outcome of a pre-act action governance gate."""

    candidate: ActionCandidate
    candidate_event_id: UUID
    governance_result: GovernanceResult | None
    governance_event_id: UUID | None
    should_execute: bool
    terminal_outcome: Literal["none", "vetoed", "error"] = "none"
    reason: str | None = None


def govern_pre_act_action(
    *,
    goal: str,
    plan: Sequence[PlanStep],
    candidate: ActionCandidate,
    event_bus: EventBus,
    episode_id: str,
    governance_policy: PreActGovernor | None,
    governance_mode: GovernanceMode,
    failure_policy: GovernanceFailurePolicy | None,
    timeout_ms: int | None,
    caused_by: UUID | None,
) -> ActionGateResult:
    """
    Emit an action candidate event and evaluate governance for a pending action.

    Returns a gate result indicating whether execution should proceed.
    """
    _validate_state_ref(candidate.state_ref)
    _validate_state_hash(candidate.state_hash)
    candidate = _ensure_candidate_id(candidate, episode_id=episode_id)
    evidence = project_payload(candidate.payload, candidate.redaction)
    recorded = evidence.for_record(candidate)

    mode = governance_mode or GovernanceMode.OFF
    if governance_policy is None or mode is GovernanceMode.OFF:
        candidate_event_id = event_bus.emit_action_candidate(candidate=recorded, caused_by=caused_by)
        return ActionGateResult(
            candidate=candidate,
            candidate_event_id=candidate_event_id,
            governance_result=None,
            governance_event_id=None,
            should_execute=True,
        )

    failure_policy = failure_policy or GovernanceFailurePolicy.default_for(mode)
    # Input preparation failures must never be treated as fail-open policy errors.
    policy_candidate = evidence.for_policy(candidate)
    governance_error: Dict[str, object] | None = None
    try:
        raw_result = _evaluate_governance(
            policy=governance_policy,
            goal=goal,
            plan=plan,
            candidate=policy_candidate,
            protect_payload=evidence.protected,
            timeout_ms=timeout_ms,
        )
    except Exception as exc:  # noqa: BLE001
        governance_error = _governance_error_payload(exc)
        raw_result = GovernanceResult(
            decision=GovernanceDecision.AUDIT,
            rule_id="rule:governance.failure",
            score=0.0,
            message="Governance evaluation failed",
            policy_id="policy:runtime.governance",
            policy_version="1.0.0",
            policy_kind="rules",
            details={"error": governance_error},
        )
        if evidence.protected:
            # The original diagnostic is part of the governance fingerprint.
            governance_error = {**governance_error, "message": REDACTED_VALUE}
            raw_result = replace(raw_result, details={"error": governance_error})

    governance_result = with_governance_context(
        _with_stable_governance_id(raw_result, episode_id=episode_id),
        mode=mode,
        failure_policy=failure_policy,
        enforced=(
            mode is GovernanceMode.ENFORCE
            and raw_result.decision is GovernanceDecision.VETO
            and governance_error is None
        ),
        error=governance_error,
    )
    candidate_event_id = event_bus.emit_action_candidate(candidate=recorded, caused_by=caused_by)
    governance_event_id = emit_governance_decision(
        event_bus=event_bus,
        episode_id=episode_id,
        plan=plan,
        governance_result=governance_result,
        caused_by=candidate_event_id,
    )

    if governance_error and mode is GovernanceMode.ENFORCE and failure_policy is GovernanceFailurePolicy.FAIL_CLOSED:
        return ActionGateResult(
            candidate=candidate,
            candidate_event_id=candidate_event_id,
            governance_result=governance_result,
            governance_event_id=governance_event_id,
            should_execute=False,
            terminal_outcome="error",
            reason="governance_failure",
        )
    if governance_result.decision is GovernanceDecision.VETO and mode is GovernanceMode.ENFORCE:
        return ActionGateResult(
            candidate=candidate,
            candidate_event_id=candidate_event_id,
            governance_result=governance_result,
            governance_event_id=governance_event_id,
            should_execute=False,
            terminal_outcome="vetoed",
            reason=governance_result.rule_id,
        )

    return ActionGateResult(
        candidate=candidate,
        candidate_event_id=candidate_event_id,
        governance_result=governance_result,
        governance_event_id=governance_event_id,
        should_execute=True,
    )


def _ensure_candidate_id(candidate: ActionCandidate, *, episode_id: str) -> ActionCandidate:
    if candidate.id:
        return candidate
    fingerprint = candidate.canonical_json()
    candidate_id = str(action_candidate_uuid(episode_id, fingerprint))
    return candidate.with_id(candidate_id)


def _validate_state_ref(state_ref: str) -> None:
    if not state_ref:
        raise ValueError("ActionCandidate.state_ref is required for auditability")


def _validate_state_hash(state_hash: str) -> None:
    if not state_hash:
        raise ValueError(
            "ActionCandidate.state_hash is required (expected sha256:<64 lowercase hex>)"
        )
    if not is_valid_sha256_state_hash(state_hash):
        raise ValueError(
            "ActionCandidate.state_hash must be 'sha256:<64 lowercase hex>', "
            f"got: {state_hash!r}"
        )


def _with_stable_governance_id(result: GovernanceResult, episode_id: str) -> GovernanceResult:
    rule_token = result.rule_id or result.policy_id or result.decision.value
    stable_id = governance_uuid(episode_id, rule_token)
    return replace(result, decision_id=stable_id)


def _evaluate_governance(
    *,
    policy: PreActGovernor,
    goal: str,
    plan: Sequence[PlanStep],
    candidate: ActionCandidate,
    protect_payload: bool,
    timeout_ms: int | None,
) -> GovernanceResult:
    evaluate_action = getattr(policy, "evaluate_action", None)

    def evaluate() -> GovernanceResult:
        if not callable(evaluate_action):
            return policy.evaluate(goal=goal, plan=plan)
        result = evaluate_action(goal=goal, plan=plan, action=candidate)
        if protect_payload:
            # Free-form diagnostics can contain fragments or reformatted inputs.
            # Retain the original verdict, rule, score and governance identifier.
            return replace(result, message=REDACTED_VALUE, details=None)
        return result

    if timeout_ms is None:
        return evaluate()
    timeout_sec = max(timeout_ms, 1) / 1000.0
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(evaluate)
        try:
            return future.result(timeout=timeout_sec)
        except FutureTimeoutError as exc:
            raise TimeoutError("governance_timeout") from exc


def _governance_error_payload(exc: Exception) -> Dict[str, object]:
    payload: Dict[str, object] = {
        "type": exc.__class__.__name__,
        "message": str(exc),
    }
    if isinstance(exc, TimeoutError):
        payload["timeout"] = True
    return payload


def emit_governance_decision(
    *,
    episode_id: str,
    event_bus: EventBus,
    plan: Sequence[PlanStep],
    governance_result: GovernanceResult,
    caused_by: UUID | None,
) -> UUID:
    """Return the decision's event ID even when a consequence follows it."""
    governance_event_id = event_bus.emit_governance(result=governance_result, caused_by=caused_by)
    if not governance_result.enforced:
        return governance_event_id

    # A rule can veto more than once. The event ID identifies this occurrence
    # and follows the episode's existing seeded or random ID factory.
    directive = PlannerDirective(
        legacy_directive_id=directive_uuid(episode_id, 0, f"governance_veto:{governance_event_id}"),
        steps=[step.id for step in plan],
        status=DirectiveStatus.BLOCKED,
        reason="governance_veto",
        applied=False,
        policy_id=governance_result.policy_id,
        policy_version=governance_result.policy_version,
        policy_kind=governance_result.policy_kind,
    )
    payload = directive.to_mapping()
    payload.update(
        {
            "rule_id": governance_result.rule_id,
            "score": governance_result.score,
            "policy": governance_result.policy_id,
        }
    )
    event_bus.emit_direction_payload(
        payload=payload,
        agent_id=governance_result.policy_id,
        caused_by=governance_event_id,
    )
    return governance_event_id
