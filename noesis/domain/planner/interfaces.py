"""
Planner and actuator interfaces for Noēsis.

Defines the contracts the application layer depends on without binding to
concrete implementations or frameworks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Mapping, Protocol, Sequence
from uuid import UUID

from ..action_candidates import ActionCandidate
from ..faculties.intuition import IntuitionAssessment
from ..state import ActionRecord, CognitiveEvent, CognitiveMetrics, NoesisState, PlanStep, StepStatus
from noesis.domain.faculties.direction import DirectionSnapshot, PlannerDirective
from noesis.domain.faculties.governance import GovernanceResult


@dataclass(slots=True)
class ActuationResult:
    """Outcome returned by an actuator after executing a plan."""

    status: str
    summary: str | None
    metrics: dict[str, float]
    reasons: list[str]
    success: bool


class Planner(Protocol):
    """Generates a sequence of plan steps for a given task."""

    def build_plan(
        self,
        *,
        goal: str,
        beliefs: Sequence[str],
        intuition: IntuitionAssessment | None = None,
    ) -> list[PlanStep]:
        ...


class Actuator(Protocol):
    """
    Carries out plan steps and records actions on the state.

    Implementations must only mutate the provided state object and must not
    perform I/O beyond the injected event bus.
    """

    def execute(
        self,
        *,
        plan: Sequence[PlanStep],
        request: "EpisodeRequest",
        state: NoesisState,
        event_bus: "EventBus",
    ) -> ActuationResult:
        ...


class EventBus(Protocol):
    """Abstraction over runtime event emission (plan, act, reflect)."""

    def emit_plan(
        self,
        *,
        steps: Sequence[PlanStep],
        rationale: str,
        source: str,
        metrics: CognitiveMetrics | None = None,
        caused_by: UUID | None = None,
    ) -> CognitiveEvent:
        ...

    def emit_direction(
        self,
        *,
        directive: PlannerDirective,
        caused_by: UUID | None = None,
    ) -> UUID:
        ...

    def emit_direction_payload(
        self,
        *,
        payload: Mapping[str, object],
        agent_id: str,
        evidence_ids: Sequence[str] | None = None,
        caused_by: UUID | None = None,
    ) -> UUID:
        ...

    def emit_action_candidate(
        self,
        *,
        candidate: ActionCandidate,
        caused_by: UUID | None = None,
    ) -> UUID:
        ...

    def emit_governance(
        self,
        *,
        result: GovernanceResult,
        caused_by: UUID | None = None,
    ) -> UUID:
        ...

    def emit_action(
        self,
        action: ActionRecord,
        *,
        metrics: CognitiveMetrics | None = None,
        step_status: StepStatus | str | None = None,
        caused_by: UUID | None = None,
    ) -> None:
        ...

    def emit_reflect(
        self,
        *,
        success: bool,
        reasons: list[str],
        metrics: CognitiveMetrics | None = None,
        caused_by: UUID | None = None,
    ) -> None:
        ...


@dataclass(frozen=True, slots=True)
class DirectionHandoff:
    """Keep event references outside the graph's steering input."""

    snapshot: DirectionSnapshot
    direction_event_id: UUID
    plan_event_id: UUID
    intuition_event_id: UUID | None

    def references(self) -> dict[str, str]:
        refs = {"direction_event_id": str(self.direction_event_id), "plan_event_id": str(self.plan_event_id)}
        if self.intuition_event_id is not None:
            refs["intuition_event_id"] = str(self.intuition_event_id)
        return refs


class EpisodeRequest(Protocol):
    """Lightweight view of the episode context available to planners/actuators."""

    goal: str
    beliefs: tuple[str, ...]

    # Consumers only read these fields. Avoid installing descriptors that
    # would block field assignment in explicit protocol subclasses.
    if TYPE_CHECKING:
        @property
        def episode_id(self) -> str: ...

        @property
        def seed(self) -> int: ...

        @property
        def adapter_label(self) -> str: ...
    else:
        episode_id: str
        seed: int
        adapter_label: str
