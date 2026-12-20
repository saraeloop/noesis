"""Execute prepared tool invocations by durable identity."""

from __future__ import annotations

from noesis.domain.tool_contract import (
    ApprovalDecisionBindingError,
    ApprovalDecisionRequiredError,
    ApprovalDecisionStatus,
    ExecutionStatus,
    IdempotencyDecision,
    PreparedToolInvocation,
    PreparedToolInvocationNotFoundError,
    ToolApprovalDecision,
    ToolExecutionResult,
)
from noesis.domain.tool_contract.event_names import (
    TOOL_APPROVED,
    TOOL_EXECUTION_FAILED,
    TOOL_EXECUTION_STARTED,
    TOOL_EXECUTION_SUCCEEDED,
    TOOL_REPLAYED,
)
from noesis.domain.tool_contract.reason_codes import IDEMPOTENCY_CONFLICT, IDEMPOTENCY_REPLAY

from .review import ReviewGuard
from .ports import (
    ApprovalDecisionRepositoryPort,
    IdempotencyStorePort,
    PreparedInvocationRepositoryPort,
    ToolDispatchPort,
    ToolEventRecorderPort,
)


def require_bound_approval(
    prepared: PreparedToolInvocation,
    approval_repository: ApprovalDecisionRepositoryPort,
    review_guard: ReviewGuard | None = None,
) -> ToolApprovalDecision:
    """Check the stored review without writing events or consuming the draft."""
    run_id, draft_id = prepared.run_id, prepared.draft_id
    if not draft_id:
        raise ApprovalDecisionBindingError("approval requires a prepared draft id")
    decision = approval_repository.load(run_id=run_id, draft_id=draft_id)
    if decision is None or decision.status is not ApprovalDecisionStatus.APPROVED:
        raise ApprovalDecisionRequiredError(
            f"approved decision required for run_id={run_id!r}, draft_id={draft_id!r}"
        )
    if decision.run_id != run_id or decision.draft_id != draft_id:
        raise ApprovalDecisionBindingError("approval decision does not match the prepared run and draft")
    if decision.request_id != prepared.request_id:
        raise ApprovalDecisionBindingError("approval decision request_id does not match prepared intent")
    if decision.candidate_id != prepared.governance.candidate_id:
        raise ApprovalDecisionBindingError("approval decision candidate_id does not match prepared intent")
    expected = review_guard.fingerprint if review_guard else prepared.payload.request_fingerprint
    if decision.reviewed_fingerprint != expected:
        raise ApprovalDecisionBindingError("approval decision fingerprint does not match prepared intent")
    if prepared.preflight is not None and decision.impact_hash != prepared.preflight.impact_hash:
        raise ApprovalDecisionBindingError("approval decision impact hash does not match prepared intent")
    if review_guard:
        review_guard.check(prepared, decision)
    return decision


def execute_prepared_tool_invocation(
    *,
    run_id: str,
    draft_id: str,
    prepared_repository: PreparedInvocationRepositoryPort,
    approval_repository: ApprovalDecisionRepositoryPort,
    idempotency_store: IdempotencyStorePort,
    dispatch: ToolDispatchPort,
    event_recorder: ToolEventRecorderPort,
    review_guard: ReviewGuard | None = None,
) -> ToolExecutionResult:
    """Load, validate, and execute a prepared invocation by durable identity."""

    prepared = prepared_repository.load(run_id=run_id, draft_id=draft_id)
    if prepared is None:
        raise PreparedToolInvocationNotFoundError(
            f"prepared invocation not found for run_id={run_id!r}, draft_id={draft_id!r}"
        )

    binding = {}
    if review_guard or prepared.governance.requires_approval:
        decision = require_bound_approval(prepared, approval_repository, review_guard)
        approval: dict[str, str | None] = {"draft_id": draft_id, "decision_id": decision.decision_id}
        if review_guard:
            binding = {"review_fingerprint": review_guard.fingerprint, "decision_id": decision.decision_id}
            approval.update(
                review_fingerprint=review_guard.fingerprint,
                approver_id=decision.approver_id,
                expires_at=decision.expires_at,
                impact_hash=decision.impact_hash,
            )
        event_recorder.record(
            run_id=run_id,
            request_id=prepared.request_id,
            event_name=TOOL_APPROVED,
            payload=approval,
        )

    evaluation = idempotency_store.evaluate(invocation=prepared)
    if evaluation.decision is IdempotencyDecision.REPLAY:
        result = ToolExecutionResult(
            request_id=prepared.request_id,
            execution_id=evaluation.replayed_execution_id or f"exec:replay:{draft_id}",
            status=ExecutionStatus.REPLAYED,
            reason_code=IDEMPOTENCY_REPLAY,
            replayed_from_execution_id=evaluation.replayed_execution_id,
            preflight=prepared.preflight,
        )
        event_recorder.record(
            run_id=run_id,
            request_id=prepared.request_id,
            event_name=TOOL_REPLAYED,
            payload={"draft_id": draft_id, "execution_id": result.execution_id},
        )
        return result
    if evaluation.decision is IdempotencyDecision.CONFLICT:
        result = ToolExecutionResult(
            request_id=prepared.request_id,
            execution_id=evaluation.replayed_execution_id or f"exec:conflict:{draft_id}",
            status=ExecutionStatus.FAILED,
            reason_code=IDEMPOTENCY_CONFLICT,
            replayed_from_execution_id=evaluation.replayed_execution_id,
            preflight=prepared.preflight,
        )
        event_recorder.record(
            run_id=run_id,
            request_id=prepared.request_id,
            event_name=TOOL_EXECUTION_FAILED,
            payload={"draft_id": draft_id, "reason_code": IDEMPOTENCY_CONFLICT},
        )
        return result

    if review_guard:
        # Preflight can take time. Do not dispatch on a superseded decision.
        if approval_repository.load(run_id=run_id, draft_id=draft_id) != decision:
            raise ApprovalDecisionBindingError("approval changed during continuation")
        review_guard.check_expiry(decision)
    event_recorder.record(
        run_id=run_id,
        request_id=prepared.request_id,
        event_name=TOOL_EXECUTION_STARTED,
        payload={
            "draft_id": draft_id,
            "candidate_id": prepared.governance.candidate_id,
            "stage": "pre_dispatch",
            **binding,
        },
    )
    if review_guard:
        # Recording start may block. Recheck the exact object handed to the
        # adapter, then read the live decision and sample time last.
        review_guard.check(prepared, decision)
        if approval_repository.load(run_id=run_id, draft_id=draft_id) != decision:
            raise ApprovalDecisionBindingError("approval changed before dispatch")
        review_guard.check_expiry(decision)
    result = dispatch.execute(invocation=prepared)
    idempotency_store.record(invocation=prepared, result=result)
    receipt = {}
    if review_guard and result.output and "exit_code" in result.output:
        # Only a completed process supplies an exit code. Never copy output streams.
        receipt = {key: result.output[key] for key in ("argv", "cwd", "exit_code")}
    event_recorder.record(
        run_id=run_id,
        request_id=prepared.request_id,
        event_name=(
            TOOL_EXECUTION_SUCCEEDED if result.status is ExecutionStatus.SUCCEEDED else TOOL_EXECUTION_FAILED
        ),
        payload={
            "draft_id": draft_id,
            "execution_id": result.execution_id,
            "reason_code": result.reason_code,
            **binding,
            **receipt,
        },
    )
    return result


__all__ = ["execute_prepared_tool_invocation"]
