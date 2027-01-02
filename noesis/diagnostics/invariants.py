"""Side-effect-free validation of raw action lineage for replay."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from noesis.diagnostics.validators import is_valid_sha256_state_hash
from noesis.domain.action_candidates import ACTION_CANDIDATE_SCHEMA_VERSION
from noesis.domain.faculties.hooks import validate_event_hooks
from noesis.domain.run_lifecycle import RunLifecycleError
from noesis.domain.tool_contract.event_names import TOOL_AUTHZ_PASSED, TOOL_EXECUTION_STARTED, TOOL_REPLAYED
from noesis.usecases.tool_invocation.recovery import denial_checkpoints

_Event = Mapping[str, Any]


@dataclass(slots=True)
class InvariantViolation:
    """Represents a single trace invariant violation."""

    event_id: str
    detail: str


def _identifier(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_summary(payload: _Event) -> bool:
    """Only the runner's aggregate can omit concrete execution lineage."""
    return (
        payload.keys() == {"synthetic", "adapter", "input_excerpt", "outcome", "reasons"}
        and payload["synthetic"] is True
        and _identifier(payload["adapter"])
        and isinstance(payload["input_excerpt"], str)
        and _identifier(payload["outcome"])
        and isinstance(payload["reasons"], list)
        and all(isinstance(reason, str) for reason in payload["reasons"])
    )


def _runtime(event: _Event, kind: str) -> bool:
    return event.get("phase") == "runtime" and event.get("event_type") == kind


def _legacy_veto(events: list[_Event]) -> bool:
    # The original ADR-008 terminal trace predates blocked Direction. Its
    # candidate, decision and termination still need a complete, valid chain.
    chain = [e for e in events if e.get("phase") in (
        "plan", "direction", "action_candidate", "governance", "act", "runtime", "terminate"
    )]
    if [e["phase"] for e in chain] != ["plan", "action_candidate", "governance", "terminate"]:
        return False
    policy = chain[2]["payload"]
    return (
        policy.get("schema_version") == "governance/1.0.0"
        and policy.get("decision") == "veto"
        and policy.get("enforced") is True
        and policy.get("mode") == "enforce"
        and policy.get("error") is None
        and _identifier(policy.get("policy_id"))
        and _identifier(policy.get("rule_id"))
        and chain[3]["payload"].get("status") == "vetoed"
    )


def _historical_veto(events: list[_Event]) -> bool:
    """Recognize the old blocked-first topology in one reader attempt only.

    This shape establishes neither producer provenance nor permission to dispatch.
    The shared traversal still checks identities, checkpoint offsets and resumes.
    """
    if not events:
        return False
    resumed = _runtime(events[0], "run.resume")
    start = 0 if resumed else next((i for i, e in enumerate(events) if e["phase"] == "plan"), len(events))
    if any(e["phase"] not in ("start", "observe", "intuition", "interpret") for e in events[:start]):
        return False
    if len(events) < start + 5:
        return False
    anchor, block, candidate, decision, outcome = events[start:start + 5]
    directive, policy = block["payload"], decision["payload"]
    if (
        block["phase"] != "direction" or block.get("caused_by") != anchor["id"]
        or directive.get("reason") != "governance_veto" or directive.get("status") != "blocked"
        or directive.get("applied") is not False
        or candidate["phase"] != "action_candidate"
        or decision["phase"] != "governance" or decision.get("caused_by") != block["id"]
        or policy.get("decision") != "veto" or policy.get("mode") != "enforce"
        or policy.get("enforced") is not True or policy.get("error") is not None
        or any(not _identifier(policy.get(k)) or policy[k] != directive.get(k)
               for k in ("rule_id", "policy_id", "policy_version", "policy_kind"))
    ):
        return False
    for event in events:
        name = event["payload"].get("event_name")
        if name == TOOL_REPLAYED or (isinstance(name, str) and name.startswith("tool.execution.")):
            return False
        if event["payload"].get("dispatched", False) is not False:
            return False
    tail = events[start + 5:]
    if outcome["phase"] == "terminate":
        # The original terminal demo omitted the candidate parent.
        parentless = not resumed and "caused_by" not in candidate
        if outcome["payload"].get("status") != "vetoed" or "caused_by" in outcome:
            return False
    elif (
        _runtime(outcome, "run.interrupt") and outcome.get("caused_by") == decision["id"]
        and outcome["payload"].get("kind") == "run.interrupt" and outcome["payload"].get("status") == "interrupted"
        and tail and _runtime(tail[0], "run.checkpoint") and tail[0].get("caused_by") == outcome["id"]
        and tail[0]["payload"].get("kind") == "run.checkpoint" and tail[0]["payload"].get("status") == "paused"
    ):
        parentless = False
        tail = tail[1:]
    else:
        return False
    return (parentless or candidate.get("caused_by") == block["id"]) and all(
        e["phase"] in ("insight", "memory", "learn") or _runtime(e, "run.state_projection") for e in tail
    )


def _check_attempt(events: list[_Event], violations: list[InvariantViolation], *, reader: bool) -> None:
    """Candidate and decision payload IDs can repeat on a later resume."""
    historical = reader and _historical_veto(events)
    anchor = candidate = decision = None
    plan = None
    directed = False
    prior_events: dict[str, _Event] = {}
    previous_action = None
    veto = failed_closed = interrupted = acted = summarized = False

    for index, event in enumerate(events):
        phase, payload = event.get("phase"), event["payload"]
        parent = event.get("caused_by")
        identity = event["id"]
        prior = prior_events.get(parent) if isinstance(parent, str) else None
        prior_events[identity] = event

        def report(detail: str) -> None:
            violations.append(InvariantViolation(str(identity), detail))

        if phase == "plan" or _runtime(event, "run.resume"):
            # Intuition may contribute a preliminary plan before the planner.
            if candidate or decision or acted or directed or interrupted or (index and _runtime(events[0], "run.resume")):
                report("late planning anchor")
            plan = anchor = identity
        elif phase == "direction":
            if payload.get("reason") == "governance_veto" or payload.get("status") == "blocked":
                if not veto and not historical:
                    report("blocked Direction without a preceding enforced veto")
            else:
                if (
                    directed or not anchor or parent != anchor or candidate or decision
                    or acted or interrupted or _runtime(events[0], "run.resume")
                ):
                    report("invalid planning Direction parent or order")
                directed = True
                anchor = identity
        elif phase == "action_candidate":
            if not _identifier(payload.get("action_candidate_id")):
                report("action_candidate missing action_candidate_id")
            if not reader and payload.get("schema_version") != ACTION_CANDIDATE_SCHEMA_VERSION:
                report("action_candidate schema_version mismatch")
            state_hash = payload.get("state_hash")
            if not reader and isinstance(state_hash, str) and not is_valid_sha256_state_hash(state_hash):
                report("action_candidate state_hash invalid")
            # The tool contract emits a separate prepared-command candidate
            # after authorization. It cannot replace the outer Act's candidate.
            if (
                prior and prior.get("phase") == "tool"
                and prior["payload"].get("event_name") == TOOL_AUTHZ_PASSED
                and isinstance(payload.get("kind"), str) and payload["kind"].startswith("tool.")
                and not (veto or failed_closed or interrupted or acted)
            ):
                continue
            if not anchor or (not historical and parent != anchor) or candidate or decision or acted or interrupted:
                report("invalid action_candidate anchor or order")
            candidate = event
        elif phase in ("governance", "governance.pre_act"):
            expected = candidate["id"] if candidate else anchor
            if not expected or (not historical and parent != expected) or decision or acted or interrupted:
                report("governance must cite the current candidate or policy-only anchor")
            decision = identity
            mode, result = payload.get("mode"), payload.get("decision")
            error = payload.get("error")
            failure_policy = payload.get("failure_policy")
            veto = payload.get("enforced") is True
            if (
                mode not in ("audit", "enforce") or result not in ("allow", "audit", "veto")
                or (error is not None and (
                    result != "audit" or not isinstance(error, Mapping)
                    or failure_policy not in ("fail_open", "fail_closed")
                ))
                or payload.get("enforced") is not (result == "veto" and mode == "enforce" and error is None)
            ):
                report("inconsistent governance decision")
            failed_closed = error is not None and mode == "enforce" and failure_policy == "fail_closed"
        elif phase == "tool" and payload.get("event_name") == TOOL_EXECUTION_STARTED:
            if veto or failed_closed or interrupted or summarized:
                report("execution start after blocked decision or attempt end")
        elif _runtime(event, "run.interrupt"):
            if not prior or interrupted:
                report("invalid interruption parent or order")
            interrupted = True
        elif _runtime(event, "run.checkpoint"):
            if not prior or (interrupted and not _runtime(prior, "run.interrupt")):
                report("invalid checkpoint parent")
            interrupted = True
        elif phase == "terminate":
            if veto and payload.get("status") != "vetoed":
                report("termination disagrees with enforced veto")
            interrupted = True
        elif phase == "act":
            acted = True
            if interrupted or failed_closed or summarized:
                report("act after interruption, termination, policy failure or summary")
            if veto:
                report("act emitted after vetoed governance")
                if parent == decision:
                    report("act caused_by vetoed governance")
            if _is_summary(payload):
                if parent is not None and parent not in (anchor, decision):
                    report("unrelated synthetic act parent")
                summarized = True
                continue
            if "synthetic" in payload and payload["synthetic"] is not False:
                report("invalid synthetic act or conflicting execution fields")
            candidate_id = payload.get("action_candidate_id")
            if candidate:
                if not _identifier(candidate_id):
                    report("side-effect act missing action_candidate_id")
                elif candidate_id != candidate["payload"].get("action_candidate_id"):
                    report("act references unknown action_candidate_id")
                if parent != (decision or candidate.get("id")):
                    report("act must cite the current governance or candidate event")
            elif "action_candidate_id" in payload or "x-action_candidate_id" in payload:
                report("act references unknown action_candidate_id")
            elif decision and parent != decision:
                report("act bypasses policy decision")
            elif not decision and parent is not None and parent not in (plan, anchor, previous_action):
                report("unrelated unguarded act parent")
            previous_action = identity
            if payload.get("x-action_candidate_id", candidate_id) != candidate_id:
                report("act candidate extension mismatch")

    if veto and not historical and not _legacy_veto(events):
        try:
            # The live hook runs before post-terminal learning is recorded.
            validate_event_hooks([e for e in events if e.get("phase") != "learn"])
        except ValueError as exc:
            violations.append(InvariantViolation(str(decision), str(exc)))


def check_action_candidate_invariants(
    events: Iterable[Mapping[str, object]],
) -> list[InvariantViolation]:
    """Validate event identities before replay strips them, preserving attempt boundaries."""
    return _check_action_candidate_invariants(events, reader=False)


def _check_action_candidate_invariants(
    events: Iterable[Mapping[str, object]], *, reader: bool,
) -> list[InvariantViolation]:
    """CLI readers validate lineage after their own schema and evidence checks."""
    violations: list[InvariantViolation] = []
    seen: set[str] = set()
    attempt: list[_Event] = []
    episode = None
    checkpoint: _Event | None = None
    reservations: set[str] = set()
    history: list[_Event] = []
    last_resume = 0
    saw_start = False
    for offset, event in enumerate(events):
        identity = event.get("id")
        # Archived observational tails predate mandatory event IDs.
        if identity is None and event.get("phase") in ("insight", "memory"):
            continue
        if not isinstance(identity, str) or not identity.strip() or identity in seen:
            violations.append(InvariantViolation(str(identity), "missing or duplicate event identity"))
            continue
        payload = event.get("payload")
        if not isinstance(payload, Mapping):
            violations.append(InvariantViolation(identity, "invalid event payload"))
            continue
        if not seen:
            episode = event.get("episode_id")
            if not _identifier(episode):
                violations.append(InvariantViolation(identity, "missing episode identity"))
        if episode != event.get("episode_id"):
            violations.append(InvariantViolation(identity, "event belongs to another episode"))
        parent = event.get("caused_by")
        if parent is not None and (not isinstance(parent, str) or parent not in seen):
            violations.append(InvariantViolation(identity, "missing preceding causal parent"))
        if event.get("phase") in ("act", "terminate") or _runtime(event, "run.interrupt"):
            checkpoint = None
        if payload.get("event_name") == TOOL_EXECUTION_STARTED:
            saw_start = True
        if _runtime(event, "run.checkpoint"):
            reservation = payload.get("checkpoint_id")
            if not isinstance(reservation, str) or not reservation.strip() or reservation in reservations:
                violations.append(InvariantViolation(identity, "missing or repeated checkpoint identity"))
            else:
                reservations.add(reservation)
            if (
                type(payload.get("event_offset")) is not int or payload.get("event_offset") != offset
                or not attempt or parent != attempt[-1]["id"]
            ):
                violations.append(InvariantViolation(identity, "invalid checkpoint offset or anchor"))
            # A proven pre-dispatch interruption can reuse its checkpoint.
            # Candidate and decision ancestry resets at each resume.
            checkpoint = event
        elif _runtime(event, "run.resume"):
            last_resume = len(history)
            if (
                not checkpoint or not parent or parent not in (attempt[-1]["id"], checkpoint.get("caused_by"))
                or not _identifier(payload.get("checkpoint_id"))
                or payload["checkpoint_id"] != checkpoint["payload"].get("checkpoint_id")
                or type(payload.get("event_offset")) is not int
                or payload.get("event_offset") != checkpoint["payload"].get("event_offset")
            ):
                violations.append(InvariantViolation(identity, "unrelated resume anchor"))
            _check_attempt(attempt, violations, reader=reader)
            attempt = []
        seen.add(identity)
        attempt.append(event)
        history.append(event)
    _check_attempt(attempt, violations, reader=reader)
    if saw_start and last_resume:
        # Reuse the read-only no-dispatch proof for the complete prefix. The
        # final attempt may itself legitimately execute a prepared command.
        try:
            denial_checkpoints([dict(e) for e in history[:last_resume]], str(episode))
        except RunLifecycleError:
            violations.append(InvariantViolation(history[last_resume]["id"], "resume after unresolved execution"))
    return violations


__all__ = ["InvariantViolation", "check_action_candidate_invariants"]
