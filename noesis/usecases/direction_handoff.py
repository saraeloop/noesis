"""Read the original advisory inputs from an ordered checkpoint prefix."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
import json
from pathlib import Path
from typing import Any
from uuid import UUID

from jsonschema import Draft202012Validator  # type: ignore[import-untyped]

from noesis.domain.faculties.direction import DirectionSnapshot, DirectionStep
from noesis.domain.faculties.intuition import (
    IntuitionAssessment,
    RiskLevel,
    SalienceSignal,
    ScrutinyLevel,
    StrategyHint,
    ToolConstraint,
)
from noesis.domain.faculties.versioning import current_version
from noesis.domain.planner.interfaces import DirectionHandoff
from noesis.domain.state import PlanKind
from noesis.trace.schema import schema_path

_Event = Mapping[str, Any]
_FIELDS = (
    "risk_level",
    "salience_signals",
    "strategy_hints",
    "tool_constraints",
    "scrutiny_level",
    "evidence_ids",
)


@lru_cache(maxsize=2)
def _validator(phase: str) -> Draft202012Validator:
    return Draft202012Validator(json.loads(Path(schema_path(phase)).read_text(encoding="utf-8")))


def _faculty(event: _Event) -> Mapping[str, Any]:
    phase = event["phase"]
    payload = event["payload"]
    if not _validator(phase).is_valid(payload) or payload["schema_version"] != current_version(phase):
        raise ValueError("Unsupported faculty record")
    return payload


def _steps(payload: Mapping[str, Any]) -> tuple[DirectionStep, ...]:
    records = payload["step_records"]
    if not isinstance(records, list) or not records:
        raise ValueError("Missing structured plan")
    steps = []
    for record in records:
        if (
            not isinstance(record["id"], str)
            or not record["id"]
            or not isinstance(record["description"], str)
        ):
            raise ValueError("Invalid plan step")
        steps.append(DirectionStep(record["id"], PlanKind(record["kind"]), record["description"]))
    if len({s.id for s in steps}) != len(steps) or payload["steps"] != [
        f"{s.kind.value}:{s.description}" for s in steps
    ]:
        raise ValueError("Inconsistent applied plan")
    return tuple(steps)


def _assessment(source: _Event, direction: _Event) -> IntuitionAssessment:
    # Direction records the normalized assessment. Intuition can omit optional
    # fields that were defaulted at the time. Never apply today's policy defaults.
    raw = _faculty(source)
    data = direction["payload"]
    if "tool_constraints" not in raw or any(key in raw and raw[key] != data[key] for key in _FIELDS):
        raise ValueError("Assessment disagrees with its source")
    if source["evidence_ids"] != data["evidence_ids"] or direction["evidence_ids"] != data["evidence_ids"]:
        raise ValueError("Assessment evidence IDs disagree")
    return IntuitionAssessment(
        risk_level=RiskLevel(data["risk_level"]),
        salience_signals=tuple(SalienceSignal(item) for item in data["salience_signals"]),
        strategy_hints=tuple(StrategyHint(item) for item in data["strategy_hints"]),
        tool_constraints=tuple(ToolConstraint(item) for item in data["tool_constraints"]),
        scrutiny_level=ScrutinyLevel(data["scrutiny_level"]),
        evidence_ids=tuple(data["evidence_ids"]),
    )


def recorded_handoff(events: Sequence[_Event], episode_id: str) -> DirectionHandoff | None:
    """Return no guidance for absent, sparse, ambiguous or inconsistent records.

    The supported runner plans once. Repeated pauses can append blocked
    Directions, but these are governance evidence and never guidance.
    """
    try:
        plans = [i for i, e in enumerate(events) if e.get("phase") == "plan"]
        if len(plans) != 1:
            return None
        index = plans[0]
        plan = events[index]
        positions = [
            i
            for i, e in enumerate(events)
            if e.get("phase") == "direction" and e["payload"]["status"] != "blocked"
        ]
        if len(positions) != 1 or positions[0] <= index:
            return None
        direction = events[positions[0]]
        data = _faculty(direction)
        if data["status"] != "applied" or data["applied"] is not True or direction["caused_by"] != plan["id"]:
            return None

        steps = _steps(plan["payload"])
        applied = {
            f"plan.steps[{i}].{key}": value
            for i, step in enumerate(steps)
            for key, value in (("description", step.description), ("kind", step.kind.value))
        }
        if any(
            change["key"] not in applied or change["after"] != applied[change["key"]]
            for change in data["diff"]
        ):
            return None

        sources = [e for e in events if e.get("phase") == "intuition"]
        assessment = None
        source_id = None
        chain = [plan, direction]
        if sources:
            (source,) = sources
            (observe,) = [e for e in events[:index] if e.get("phase") == "observe"]
            (interpret,) = [e for e in events[:index] if e.get("phase") == "interpret"]
            if source["caused_by"] != observe["id"]:
                return None
            if (
                plan["caused_by"] != interpret["id"]
                or interpret["caused_by"] != source["id"]
                or data["intuition_event_id"] != source["id"]
            ):
                return None
            chain = [observe, source, interpret, plan, direction]
            source_id = UUID(source["id"])
            assessment = _assessment(source, direction)
        elif "intuition_event_id" in data or any(key in data for key in _FIELDS):
            return None

        ids = [e["id"] for e in chain]
        if len(set(ids)) != len(ids) or any(
            e["episode_id"] != episode_id or str(UUID(e["id"])) != e["id"] for e in chain
        ):
            return None
        if [e.get("id") for e in events if e.get("id") in ids] != ids:
            return None
        return DirectionHandoff(
            snapshot=DirectionSnapshot(steps, assessment),
            direction_event_id=UUID(direction["id"]),
            plan_event_id=UUID(plan["id"]),
            intuition_event_id=source_id,
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        # Historical optional fields cannot be recovered by coercing missing
        # data to empty lists. This never catches lifecycle integrity errors.
        return None
