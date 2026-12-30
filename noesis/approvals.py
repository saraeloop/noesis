"""Trusted-host API for one approval-gated subprocess with a declared file target."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
import re
from pathlib import Path
from typing import Any, Sequence
from uuid import uuid4

from .domain.run_lifecycle import RunSealedError
from .domain.tool_contract import (
    ApprovalDecisionBindingError,
    ApprovalDecisionStatus,
    EffectKind,
    ExecutionContext,
    GovernanceContext,
    RiskTier,
    SecurityContext,
    ToolApprovalDecision,
    ToolProtocol,
    canonical_json,
    fingerprint_payload,
)
from .infrastructure.tool_invocation.repositories import (
    FileApprovalDecisionRepository,
    FilePreparedInvocationRepository,
)
from .io import _check_artifact, _check_directory, _episode_dir, _episode_layout
from .trace.events import read_events
from .usecases.run_lifecycle import RunLifecycleService, create_run_lifecycle_service
from .usecases.tool_invocation.models import ToolInvocationInput
from .usecases.tool_invocation.review import FILE_COMMAND, checkpoint_review, governance_tags, review_payload

__all__ = [
    "prepare_subprocess",
    "pending_review",
    "record_decision",
    "RunSealedError",
    "ApprovalDecisionBindingError",
]


def prepare_subprocess(
    task: str,
    *,
    argv: Sequence[str],
    target: str | Path,
    timeout_ms: int = 30_000,
) -> str:
    """Propose argv plus an absolute final target argument. Return the episode ID."""
    from . import session_provider
    from .core import prepare_file_command

    if isinstance(argv, str) or not argv or not all(isinstance(x, str) and "\0" not in x for x in argv):
        raise ValueError("argv must contain an executable and valid string arguments")
    if type(timeout_ms) is not int or timeout_ms <= 0:
        raise ValueError("timeout_ms must be a positive integer")
    executable = Path(argv[0]).resolve(strict=True)
    path = Path(target).resolve()
    if not executable.is_file() or not path.parent.is_dir() or (path.exists() and not path.is_file()):
        raise ValueError("expected a local executable and a file target with an existing parent")
    session = session_provider().current()
    command = [str(executable), *argv[1:]]

    def propose(run_id: str) -> ToolInvocationInput:
        return ToolInvocationInput(
            run_id=run_id,
            request_id=str(uuid4()),
            protocol=ToolProtocol.SUBPROCESS,
            tool=FILE_COMMAND,
            raw_payload={"argv": command, "target": str(path), "timeout_ms": timeout_ms},
            execution=ExecutionContext(timeout_ms=timeout_ms, retry_limit=0),
            security=SecurityContext(
                principal_id="local-host",
                scopes=("prepare",),
                policy_scope="prepare-only",
                authn_method="host-asserted",
            ),
            governance=GovernanceContext(
                effect_kind=EffectKind.WRITE,
                risk_tier=RiskTier.HIGH,
                candidate_id=None,
                requires_approval=True,
                tags=governance_tags(session.config_snapshot),
            ),
        )

    with session._lock.scoped():
        return prepare_file_command(task, request_factory=propose, context=session.context)


def _validate_episode_id(episode_id: str) -> None:
    if not episode_id.startswith("ep_") or Path(episode_id).name != episode_id:
        raise ValueError("expected an episode ID")


def _service(episode_id: str) -> RunLifecycleService:
    from . import session_provider

    _validate_episode_id(episode_id)
    return create_run_lifecycle_service(context=session_provider().current().context, workspace=None, run_id=episode_id)


def _pending(
    episode_id: str, service: RunLifecycleService, *, identity: os.stat_result | None = None,
) -> tuple[Path, dict[str, Any]]:
    root = service.resolve_run_dir(episode_id)
    events = read_events(root)
    latest = next((e for e in reversed(events) if e.get("event_type") == "run.checkpoint"), None)
    if latest is None or not checkpoint_review(events):
        raise ApprovalDecisionBindingError("no checkpointed file command to review")
    if identity is not None:
        for name in ("events.jsonl", "state.json", "final.json", "manifest.json",
                     "learn.jsonl", "summary.json", "prompts.jsonl"):
            _check_artifact(root, name, identity=identity)
        checkpoint_id = latest["payload"]["checkpoint_id"]
        if re.fullmatch(r"chk_[A-Za-z0-9_-]+", checkpoint_id):
            _check_artifact(root, Path("checkpoints") / checkpoint_id / "checkpoint.json", identity=identity)
    checkpoint = service.load_checkpoint_for_resume(
        episode_id, checkpoint_id=latest["payload"]["checkpoint_id"]
    )
    fingerprint = checkpoint_review(events[: checkpoint.event_offset])
    if identity is not None:
        directory = _check_artifact(root, "tool_invocations/prepared", identity=identity)
        if directory.exists():
            for path in directory.iterdir():
                if path.name.endswith(".json"):
                    _check_artifact(root, path.relative_to(root), identity=identity)
    prepared = FilePreparedInvocationRepository(run_dir=root).load_pending_for_run(run_id=episode_id)
    if not fingerprint or prepared is None:
        raise ApprovalDecisionBindingError("no pending file command")
    invocation = review_payload(prepared)
    if fingerprint_payload(invocation) != fingerprint:
        raise ApprovalDecisionBindingError("prepared action differs from checkpoint")
    return root, {
        "checkpoint_id": checkpoint.checkpoint_id,
        "review_fingerprint": fingerprint,
        "invocation": invocation,
    }


def pending_review(episode_id: str) -> dict[str, Any]:
    """Return a detached JSON snapshot for presentation and subsequent submission."""
    _validate_episode_id(episode_id)
    layout = _episode_layout()
    root = _episode_dir(episode_id, layout)
    if root is None:
        raise FileNotFoundError(f"run '{episode_id}' was not found")
    identity = root.lstat()
    _check_artifact(root, "events.jsonl", identity=identity)

    # Pin validation to this read location only. Submission must independently
    # acquire admission and recompute the review under its own binding.
    service = RunLifecycleService(layout=layout, bound_run_dir=root)
    _, review = _pending(episode_id, service, identity=identity)
    _check_directory(root, identity)
    return json.loads(canonical_json(review))


def record_decision(
    episode_id: str,
    *,
    review: dict[str, Any],
    approver_id: str,
    approved: bool,
    expires_at: datetime | None = None,
) -> str:
    """Replace the current decision after external authentication. False also revokes."""
    from . import session_provider

    session = session_provider().current()
    with session._lock.scoped(), _service(episode_id).admit(episode_id) as service:
        root, expected = _pending(episode_id, service)
        if canonical_json(review) != canonical_json(expected):
            raise ApprovalDecisionBindingError("submit the exact review for this episode and checkpoint")
        if type(approved) is not bool or not isinstance(approver_id, str) or not approver_id.strip():
            raise ValueError("a boolean decision and nonempty reviewer identity are required")
        if approved and (not isinstance(expires_at, datetime) or expires_at.utcoffset() is None):
            raise ValueError("approval requires a timezone-aware expiry")
        invocation = expected["invocation"]
        decision = ToolApprovalDecision(
            decision_id=str(uuid4()),
            run_id=episode_id,
            request_id=invocation["request_id"],
            draft_id=invocation["draft_id"],
            candidate_id=invocation["governance"]["candidate_id"],
            status=ApprovalDecisionStatus.APPROVED if approved else ApprovalDecisionStatus.REJECTED,
            reviewed_fingerprint=expected["review_fingerprint"],
            impact_hash=invocation["preflight"]["impact_hash"],
            approver_id=approver_id,
            expires_at=expires_at.astimezone(timezone.utc).isoformat() if approved and expires_at else None,
        )
        FileApprovalDecisionRepository(run_dir=root).save(decision)
        return decision.decision_id
