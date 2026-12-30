"""Canonical faculty hook ordering."""

from __future__ import annotations

from collections import Counter
from itertools import pairwise
from typing import Any, Mapping, Sequence, Tuple

FACULTY_HOOK_ORDER: Tuple[str, ...] = (
    "observe",
    "intuition",
    "interpret",
    "plan",
    "direction",
    "action_candidate",
    "governance",
    "act",
    "reflect",
    "learn",
    "terminate",
    "insight",
)

_ORDER_INDEX = {phase: index for index, phase in enumerate(FACULTY_HOOK_ORDER)}
_ALIASES = {
    "governance.pre_act": "governance",
    "finalize": "insight",
}


def validate_hook_sequence(phases: Sequence[str]) -> None:
    """
    Ensure that observed phases respect the canonical hook order.

    Extra phases are ignored, but any canonical phase that appears must respect
    the monotonic ordering with the optional `governance` occurring before `act`.
    """
    last_position = -1
    first_occurrence: dict[str, int] = {}
    for idx, phase in enumerate(phases):
        normalized = _ALIASES.get(phase, phase)
        if normalized in _ORDER_INDEX and normalized not in first_occurrence:
            first_occurrence[normalized] = idx

    last_position = -1
    for canonical in FACULTY_HOOK_ORDER:
        if canonical not in first_occurrence:
            continue
        position = first_occurrence[canonical]
        if position < last_position:
            raise ValueError(f"Phase '{canonical}' occurred out of order.")
        last_position = position

    pre_act = first_occurrence.get("governance")
    act = first_occurrence.get("act")
    if pre_act is not None and act is not None and pre_act > act:
        raise ValueError("governance must precede act in the hook sequence.")


_Event = Mapping[str, Any]


def _role(event: _Event) -> str:
    phase = str(event.get("phase", ""))
    if phase == "runtime":
        kind = event.get("event_type")
        if isinstance(kind, str) and kind in ("run.resume", "run.interrupt", "run.checkpoint"):
            return kind
        return phase
    if phase in ("run.resume", "run.interrupt", "run.checkpoint"):
        raise ValueError("Lifecycle hooks require a runtime event")
    return _ALIASES.get(phase, phase)


def validate_event_hooks(events: Sequence[_Event]) -> None:
    """Check the active writer attempt, leaving checkpointed history intact."""
    start = next((i for i in reversed(range(len(events))) if _role(events[i]) == "run.resume"), 0)
    attempt = events[start:]
    consequence = None
    for event in attempt:
        role = _role(event)
        payload = event.get("payload", {})
        if (role == "direction" and payload.get("reason") == "governance_veto") or (
            role == "governance" and payload.get("enforced") is True
        ):
            counts = Counter(e["id"] for e in events if isinstance(e.get("id"), str))
            consequence = _validate_veto_chain(attempt, counts)
            break
    # The public phase-only validator cannot distinguish a consequence from
    # planning Direction. Exclude only the specific record proven above.
    validate_hook_sequence([_role(e) for e in attempt if e is not consequence])


def _validate_veto_chain(attempt: Sequence[_Event], counts: Counter[str]) -> _Event:
    """Recognize one writer-produced veto, ignoring unrelated observational rows."""
    roles = {
        "plan", "run.resume", "direction", "action_candidate", "governance", "act",
        "terminate", "run.interrupt", "run.checkpoint",
    }
    chain = [e for e in attempt if _role(e) in roles]
    episode = attempt[0].get("episode_id")
    for event in chain:
        identity = event.get("id")
        if (
            not isinstance(identity, str) or not identity.strip() or counts[identity] != 1
            or not episode or event.get("episode_id") != episode
        ):
            raise ValueError("Invalid governance event identity")

    # A resumed attempt starts at run.resume, never at the old plan. The
    # policy-only runner does not emit a candidate. Neither path can borrow
    # an earlier attempt's event, even when rule and payload IDs repeat.
    order = [_role(e) for e in chain]
    if "governance" not in order:
        raise ValueError("Blocked Direction requires a governance decision")
    index = order.index("governance")
    prefix = order[:index]
    if prefix and prefix[-1] == "action_candidate":
        prefix.pop()
    if prefix not in (["plan"], ["plan", "direction"], ["run.resume"]):
        raise ValueError("Invalid governance veto anchor")
    if prefix == ["plan", "direction"] and chain[1].get("payload", {}).get("reason") == "governance_veto":
        raise ValueError("Blocked Direction cannot precede governance")
    if order[index + 1:] not in (
        ["direction", "terminate"],
        ["direction", "run.interrupt"],
        ["direction", "run.interrupt", "run.checkpoint"],
    ):
        raise ValueError("Invalid governance veto order")

    decision, blocked, outcome = chain[index:index + 3]
    for parent, child in pairwise(chain[:index + 2]):
        if child.get("caused_by") != parent["id"]:
            raise ValueError("Invalid governance event parent")
    policy = decision.get("payload", {})
    directive = blocked.get("payload", {})
    if (
        policy.get("decision") != "veto" or policy.get("mode") != "enforce"
        or policy.get("enforced") is not True or policy.get("error") is not None
        or directive.get("reason") != "governance_veto" or directive.get("status") != "blocked"
        or directive.get("applied") is not False
        or not policy.get("rule_id") or not policy.get("policy_id")
        or any(policy.get(k) != directive.get(k) for k in ("rule_id", "policy_id", "policy_version", "policy_kind"))
    ):
        raise ValueError("Invalid governance veto consequence")
    if order[index + 2] == "run.interrupt" and outcome.get("caused_by") != decision["id"]:
        raise ValueError("Invalid governance veto interruption")
    if order[-1] == "run.checkpoint" and chain[-1].get("caused_by") != outcome["id"]:
        raise ValueError("Invalid governance veto checkpoint")
    return blocked


__all__ = ["FACULTY_HOOK_ORDER", "validate_hook_sequence"]
