"""Read-only checks for prepared attempts while the caller owns an unsealed episode."""

from __future__ import annotations

from typing import Any, NoReturn

from noesis.domain.run_lifecycle import RunLifecycleError
from noesis.domain.tool_contract.event_names import (
    TOOL_APPROVAL_PENDING,
    TOOL_APPROVED,
    TOOL_AUTHZ_DENIED,
    TOOL_EXECUTION_STARTED,
    TOOL_REPLAYED,
)

_Event = dict[str, Any]


RECONCILIATION = (
    "Unresolved tool execution. Stop retries, check for live children and "
    "reconcile external effects independently at the destination. "
    "Reconciliation does not authorize redispatch."
)


def _unresolved() -> NoReturn:
    raise RunLifecycleError(RECONCILIATION)


def _required(record: _Event, key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        _unresolved()
    return value


def _payload(event: _Event) -> _Event:
    payload = event.get("payload")
    if not isinstance(payload, dict):
        _unresolved()
    return payload


def _check_start(events: list[_Event], index: int, pending: _Event) -> None:
    # Never match a denial across a second attempt or resume.
    if index < 2 or index + 1 >= len(events):
        _unresolved()
    approval, start, denial = events[index - 1 : index + 2]
    approved, intent, denied = map(_payload, (approval, start, denial))
    if (
        any(event.get("phase") != "tool" for event in (approval, start, denial))
        or approved.get("event_name") != TOOL_APPROVED
        or approval.get("caused_by") != events[index - 2]["id"]
        or start.get("caused_by") != approval["id"]
        or intent.get("stage") != "pre_dispatch"
        or denied.get("event_name") != TOOL_AUTHZ_DENIED
        or denial.get("caused_by") != start["id"]
    ):
        _unresolved()

    # Live decisions can be replaced after a valid re-pause. Bind the
    # historical start to its own approval and the original pending review.
    for key in ("draft_id", "request_id"):
        expected = _required(pending, key)
        if any(record.get(key) != expected for record in (approved, intent, denied)):
            _unresolved()
    fingerprint = _required(pending, "review_fingerprint")
    candidate = _required(pending, "candidate_id")
    decision = _required(approved, "decision_id")
    if (
        approved.get("review_fingerprint") != fingerprint
        or intent.get("review_fingerprint") != fingerprint
        or intent.get("decision_id") != decision
        or intent.get("candidate_id") != candidate
        # Optional repeated bindings cannot contradict the required ones.
        or approved.get("candidate_id", candidate) != candidate
        or denied.get("candidate_id", candidate) != candidate
        or denied.get("decision_id", decision) != decision
        or denied.get("review_fingerprint", fingerprint) != fingerprint
    ):
        _unresolved()
    _required(approved, "approver_id")


def _repause(events: list[_Event], index: int) -> tuple[int, str]:
    if index + 2 >= len(events):
        _unresolved()
    denial, interrupt, checkpoint = events[index : index + 3]
    stopped, paused = _payload(interrupt), _payload(checkpoint)
    checkpoint_id = _required(paused, "checkpoint_id")
    if (
        interrupt.get("phase") != "runtime"
        or interrupt.get("event_type") != "run.interrupt"
        or interrupt.get("caused_by") != denial["id"]
        or stopped.get("kind") != "run.interrupt"
        or stopped.get("status") != "interrupted"
        or checkpoint.get("phase") != "runtime"
        or checkpoint.get("event_type") != "run.checkpoint"
        or checkpoint.get("caused_by") != interrupt["id"]
        or paused.get("kind") != "run.checkpoint"
        or paused.get("status") != "paused"
        or paused.get("event_offset") != index + 2
        or paused.get("checkpoint_path")
        != f"checkpoints/{checkpoint_id}/checkpoint.json"
    ):
        _unresolved()
    return index + 2, checkpoint_id


def denial_checkpoints(events: list[_Event], episode_id: str) -> list[tuple[int, str]]:
    """Require a complete no-dispatch proof for every start, even before a checkpoint."""
    pending = None
    starts = []
    denials = []
    for index, event in enumerate(events):
        payload = event.get("payload")
        name = payload.get("event_name") if isinstance(payload, dict) else None
        if event.get("phase") == "tool" and isinstance(payload, dict):
            if payload.get("dispatched", False) is not False:
                _unresolved()
        if name == TOOL_EXECUTION_STARTED:
            if pending is None:
                _unresolved()
            starts.append(index)
        elif name == TOOL_REPLAYED or (
            isinstance(name, str) and name.startswith("tool.execution.")
        ):
            # A receipt in an unsealed episode is never permission to retry.
            _unresolved()
        elif name == TOOL_APPROVAL_PENDING:
            if pending is not None or event.get("phase") != "tool":
                _unresolved()
            pending = _payload(event)
        elif pending is not None and event.get("phase") in ("act", "terminate"):
            _unresolved()
        elif pending is not None and event.get("phase") == "tool":
            if name == TOOL_AUTHZ_DENIED:
                if _payload(event).get("dispatched") is not False:
                    _unresolved()
                denials.append(index)
            elif name != TOOL_APPROVED or "stage" in _payload(event):
                _unresolved()

    if not starts or pending is None:
        return []

    ids = {_required(event, "id") for event in events}
    if len(ids) != len(events) or any(
        event.get("episode_id") != episode_id for event in events
    ):
        _unresolved()
    for index in starts:
        _check_start(events, index, pending)

    # A later denial before its own start can also update state.json.
    # Retain each causal anchor, including the most recent re-pause.
    return [_repause(events, index) for index in denials if index > starts[0]]
