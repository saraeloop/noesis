"""Bind the public file-target review to the checkpointed preparation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any

from noesis.domain.tool_contract import (
    ApprovalDecisionBindingError,
    PreparedToolInvocation,
    ToolApprovalDecision,
    ToolIdentity,
    fingerprint_payload,
)
from noesis.interfaces.config import ConfigSnapshot

from .ports import ToolPreflightPort

FILE_COMMAND = ToolIdentity(namespace="local", name="file_command", version="1")


def governance_tags(config: ConfigSnapshot) -> tuple[str, ...]:
    return (
        f"mode:{config.governance_mode.value}",
        f"failure_policy:{config.governance_failure_policy.value}",
        f"timeout_ms:{config.governance_timeout_ms}",
    )


def review_payload(prepared: PreparedToolInvocation) -> dict[str, Any]:
    """Project the material fields of the public, non-secret subprocess."""
    if prepared.tool != FILE_COMMAND or not prepared.governance.requires_approval or not prepared.preflight:
        raise ApprovalDecisionBindingError("expected an approval-gated file command")
    data = asdict(prepared)
    del data["status"]  # Lifecycle status changes after dispatch.
    data["payload"] = data["payload"]["normalized_payload"]
    if fingerprint_payload(data["payload"]) != prepared.payload.request_fingerprint:
        raise ApprovalDecisionBindingError("prepared payload fingerprint mismatch")
    return data


@dataclass(frozen=True, slots=True)
class ReviewGuard:
    fingerprint: str
    preflight: ToolPreflightPort
    governance: tuple[str, ...]

    def check(self, prepared: PreparedToolInvocation, decision: ToolApprovalDecision) -> None:
        if fingerprint_payload(review_payload(prepared)) != self.fingerprint:
            raise ApprovalDecisionBindingError("prepared action differs from checkpoint")
        if prepared.governance.tags != self.governance:
            raise ApprovalDecisionBindingError("governance settings changed")
        if not decision.approver_id or not decision.decision_id:
            raise ApprovalDecisionBindingError("missing reviewer or decision identity")
        try:
            current = self.preflight.compute(invocation=prepared)
        except (OSError, ValueError, RuntimeError) as exc:
            raise ApprovalDecisionBindingError("cannot verify preflight") from exc
        if current != prepared.preflight:
            raise ApprovalDecisionBindingError("file preflight changed")
        self.check_expiry(decision)

    @staticmethod
    def check_expiry(decision: ToolApprovalDecision) -> None:
        try:
            expiry = datetime.fromisoformat(decision.expires_at or "")
        except ValueError as exc:
            raise ApprovalDecisionBindingError("invalid approval expiry") from exc
        if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
            raise ApprovalDecisionBindingError("approval expired or missing timezone")


def checkpoint_review(events: list[dict[str, Any]]) -> str | None:
    """Read the binding from the original pending event, including after a second pause."""
    for event in reversed(events):
        payload = event.get("payload", {})
        if (
            event.get("phase") == "tool"
            and isinstance(payload, dict)
            and payload.get("event_name") == "tool.approval.pending"
        ):
            return payload.get("review_fingerprint")
    return None
