"""Adapter-backed actuator for running callable/graph executions."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial, partialmethod
from typing import Any, Callable, Optional, Sequence
import inspect

from noesis._graph_errors import _GraphFailure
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
    # Returning tells us only what was offered to the mapper, even if the graph fails.
    receipt: dict[str, Any] = {"boundary": "mapper", "offered": handoff is not None}
    if handoff:
        receipt.update(handoff.references())
    return payload, {"x-direction-handoff": receipt}


def _reject_awaitable(value: Any) -> None:
    if not inspect.isawaitable(value):
        return
    # A wrapper may already have started work. Never drive, cancel or retry it.
    if inspect.iscoroutine(value) and inspect.getcoroutinestate(value) == inspect.CORO_CREATED:
        value.close()
    raise TypeError(
        "Synchronous execution received an awaitable. Use solve_async for a new async run. "
        "Check for effects before retrying."
    )


def _unwrap_entry(target: Any) -> Any:
    """Unwrap standard method descriptors without running user binding code."""
    while isinstance(target, (staticmethod, classmethod, partial, partialmethod)):
        target = target.func if isinstance(target, (partial, partialmethod)) else target.__func__
    return target


def validate_sync_graph(graph: Any) -> None:
    """Reject known async entry points without binding descriptors or invoking the graph."""
    if inspect.isfunction(type(graph).__getattribute__):
        return  # A custom lookup may replace even a declared method.
    for name in ("invoke", "run"):
        try:
            target = inspect.getattr_static(graph, name)
        except AttributeError:
            if inspect.getattr_static(type(graph), "__getattr__", None) is not None:
                return  # A proxy can supply a higher-priority method at invocation.
            continue
        break
    else:
        if not callable(graph):
            _reject_awaitable(graph)  # A factory may itself return a coroutine.
            return
        target = graph

    target = _unwrap_entry(target)
    call = inspect.getattr_static(type(target), "__call__", None)
    if inspect.iscoroutinefunction(target) or inspect.iscoroutinefunction(_unwrap_entry(call)):
        raise TypeError(
            "Expected a synchronous graph. Use solve_async for a new async run. "
            "resume_run requires a synchronous graph."
        )


def _graph_entry(graph: Any) -> Callable[[Any], Any]:
    if hasattr(graph, "invoke"):
        return graph.invoke
    if hasattr(graph, "run"):
        return graph.run
    if callable(graph):
        return graph
    raise TypeError("object is neither runnable nor callable")


def _invoke_graph(graph: Any, payload: Any, failure: _GraphFailure | None) -> Any:
    entry = _graph_entry(graph)
    capture = failure if callable(entry) else None
    try:
        return entry(payload)
    except Exception as exc:
        # A non-callable attribute is a resolution error, not an invocation.
        if capture is not None:
            capture.invocation = exc
        raise


async def _invoke_graph_async(graph: Any, payload: Any, failure: _GraphFailure | None) -> Any:
    result = _invoke_graph(graph, payload, failure)
    if not inspect.isawaitable(result):
        return result
    try:
        return await result
    except Exception as exc:
        if failure is not None:
            failure.invocation = exc
        raise


@dataclass(slots=True)
class AdapterActuator(Actuator):
    """Executes an external graph/callable while keeping governance in the runner."""

    graph: Any
    tool_label: str
    input_mapper: Optional[Callable[[str], Any]] = None
    _graph_failure: _GraphFailure | None = None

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
            result = _invoke_graph(self.graph, payload, self._graph_failure)
            _reject_awaitable(result)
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


@dataclass(slots=True)
class AsyncAdapterActuator(Actuator):
    """Executes an external graph/callable with async-aware invocation."""

    graph: Any
    tool_label: str
    input_mapper: Optional[Callable[[str], Any]] = None
    _graph_failure: _GraphFailure | None = None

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
            result = await _invoke_graph_async(self.graph, payload, self._graph_failure)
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
