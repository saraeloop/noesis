"""Adapter-backed actuator for running callable/graph executions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Optional, Sequence
import inspect

from noesis.domain.planner.interfaces import ActuationResult, Actuator, DirectionHandoff, EpisodeRequest, EventBus
from noesis.domain.state import NoesisState

EXCERPT_IN_LEN: int = 120
EXCERPT_OUT_LEN: int = 400


def _resolve_input_mapper(graph: Any) -> Optional[Callable[[str], Any]]:
    mapper = getattr(graph, "__noesis_input_mapper__", None)
    return mapper if callable(mapper) else None


def _map_input(
    graph: Any, mapper: Callable[[str], Any] | None, request: EpisodeRequest,
) -> tuple[Any, dict[str, Any]]:
    # Only an explicit declaration opts in. Dynamic proxies may synthesize any attribute.
    direction_mapper = None
    if inspect.getattr_static(graph, "__noesis_direction_mapper__", None) is not None:
        direction_mapper = getattr(graph, "__noesis_direction_mapper__", None)
    if direction_mapper is None:
        return (mapper(request.goal) if mapper else request.goal), {}

    handoff: DirectionHandoff | None = getattr(request, "direction_handoff", None)
    direction = handoff.snapshot if handoff else None
    payload = direction_mapper(request.goal, direction=direction)
    if inspect.isawaitable(payload) or inspect.isgenerator(payload) or inspect.isasyncgen(payload):
        if inspect.iscoroutine(payload):
            payload.close()
        raise TypeError("Direction mappers must return a payload synchronously")
    # A successful mapper return establishes receipt at this boundary only.
    receipt: dict[str, Any] = {"boundary": "mapper", "delivered": handoff is not None}
    if handoff:
        receipt["direction_event_id"] = str(handoff.direction_event_id)
        receipt["plan_event_id"] = str(handoff.plan_event_id)
        if handoff.intuition_event_id is not None:
            receipt["intuition_event_id"] = str(handoff.intuition_event_id)
    return payload, {"x-direction-handoff": receipt}


def _invoke_graph(graph: Any, payload: Any) -> Any:
    if hasattr(graph, "invoke"):
        return graph.invoke(payload)
    if hasattr(graph, "run"):
        return graph.run(payload)
    if callable(graph):
        return graph(payload)
    raise TypeError("object is neither runnable nor callable")


@dataclass(slots=True)
class AdapterActuator(Actuator):
    """Executes an external graph/callable while keeping governance in the runner."""

    graph: Any
    tool_label: str
    input_mapper: Optional[Callable[[str], Any]] = None

    def __post_init__(self) -> None:
        if self.input_mapper is None:
            self.input_mapper = _resolve_input_mapper(self.graph)

    def execute(
        self,
        *,
        plan: Sequence,
        request: "EpisodeRequest",
        state: NoesisState,
        event_bus: EventBus,
    ) -> ActuationResult:
        input_text = request.goal
        input_excerpt = str(input_text)[:EXCERPT_IN_LEN]
        payload, extensions = _map_input(self.graph, self.input_mapper, request)

        summary: str | None = None
        reasons: list[str] = []
        success = True
        status = "ok"
        try:
            result = _invoke_graph(self.graph, payload)
            summary = str(result)[:EXCERPT_OUT_LEN]
            reasons.append("adapter_ok")
        except Exception as exc:  # noqa: BLE001
            status = "error"
            success = False
            summary = str(exc)
            reasons.append("adapter_error")

        action = state.record_action(
            kind="adapter",
            tool=self.tool_label,
            input_excerpt=input_excerpt,
            result_status="ok" if success else "error",
            step_id=plan[-1].id if plan else None,
            extensions=extensions,
        )
        event_bus.emit_action(action)

        return ActuationResult(
            status=status,
            summary=summary,
            metrics={"success": 1.0 if success else 0.0},
            reasons=reasons,
            success=success,
        )


async def _invoke_graph_async(graph: Any, payload: Any) -> Any:
    if hasattr(graph, "invoke"):
        result = graph.invoke(payload)
    elif hasattr(graph, "run"):
        result = graph.run(payload)
    elif callable(graph):
        result = graph(payload)
    else:
        raise TypeError("object is neither runnable nor callable")
    if inspect.isawaitable(result):
        return await result
    return result


@dataclass(slots=True)
class AsyncAdapterActuator(Actuator):
    """Executes an external graph/callable with async-aware invocation."""

    graph: Any
    tool_label: str
    input_mapper: Optional[Callable[[str], Any]] = None

    def __post_init__(self) -> None:
        if self.input_mapper is None:
            self.input_mapper = _resolve_input_mapper(self.graph)

    async def execute(
        self,
        *,
        plan: Sequence,
        request: "EpisodeRequest",
        state: NoesisState,
        event_bus: EventBus,
    ) -> ActuationResult:
        input_text = request.goal
        input_excerpt = str(input_text)[:EXCERPT_IN_LEN]
        payload, extensions = _map_input(self.graph, self.input_mapper, request)

        summary: str | None = None
        reasons: list[str] = []
        success = True
        status = "ok"
        try:
            result = await _invoke_graph_async(self.graph, payload)
            summary = str(result)[:EXCERPT_OUT_LEN]
            reasons.append("adapter_ok")
        except Exception as exc:  # noqa: BLE001
            status = "error"
            success = False
            summary = str(exc)
            reasons.append("adapter_error")

        action = state.record_action(
            kind="adapter",
            tool=self.tool_label,
            input_excerpt=input_excerpt,
            result_status="ok" if success else "error",
            step_id=plan[-1].id if plan else None,
            extensions=extensions,
        )
        event_bus.emit_action(action)

        return ActuationResult(
            status=status,
            summary=summary,
            metrics={"success": 1.0 if success else 0.0},
            reasons=reasons,
            success=success,
        )
