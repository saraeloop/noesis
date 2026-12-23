from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from noesis.domain.planner.interfaces import ActuationResult, Actuator
from noesis.domain.planner.minimal import MinimalActuator, MinimalPlanner
from noesis.domain.state import CognitiveMetrics, LineageTracker
from noesis.infrastructure.state_repository import EpisodeContext, RuntimeStateRepository
from noesis.interfaces.observability import RuntimeEventBus
from noesis.runtime.clock import RuntimeClock
from noesis.runtime.determinism import DeterministicClock
from noesis.runtime.events_emitter import CognitiveEventEmitter
from noesis.runtime.plan_projection import project_plan_state
from noesis.runtime.state_projection import project_actions
from noesis.trace.events import read_events
from noesis.usecases.episode_runner import EpisodeDependencies, EpisodeInstrumentation, EpisodeRequest, EpisodeRunner


@dataclass(slots=True)
class _NoMutationActuator(Actuator):
    def execute(self, *, plan, request, state, event_bus):  # type: ignore[no-untyped-def]
        action = state.record_action(
            kind="adapter",
            tool="adapter:test",
            input_excerpt=request.goal,
            result_status="ok",
            step_id=plan[-1].id if plan else None,
        )
        event_bus.emit_action(action)
        return ActuationResult(
            status="ok",
            summary="done",
            metrics={"success": 1.0},
            reasons=[],
            success=True,
        )


def _make_runner(
    tmp_path: Path,
    *,
    planner,
    actuator,
    adapter_label: str,
    clock: DeterministicClock | None = None,
) -> tuple[EpisodeRunner, EpisodeContext]:
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    context = EpisodeContext(
        run_dir=run_dir,
        episode_id="ep_projection",
        seed=0,
        task="Capture a projection-safe plan",
        tags={},
        adapter_label=adapter_label,
        started_at="2025-01-01T00:00:00Z",
    )
    emitter = CognitiveEventEmitter(run_dir=run_dir)
    lineage = LineageTracker()
    deps = EpisodeDependencies(
        planner=planner,
        actuator=actuator,
        event_bus=RuntimeEventBus(
            context=context,
            emitter=emitter,
            lineage=lineage,
            clock=clock or RuntimeClock(),
        ),
        state_repository=RuntimeStateRepository(context=context),
    )
    if clock is None:
        return EpisodeRunner(deps), context
    ports = EpisodeInstrumentation(clock=clock, emitter=emitter, lineage=lineage, now=clock.now)
    return EpisodeRunner(deps, instrumentation=ports), context


def _read_state_plan(run_dir: Path) -> dict[str, object]:
    state = json.loads((run_dir / "state.json").read_text(encoding="utf-8"))
    plan = state.get("plan")
    assert isinstance(plan, dict)
    return plan


def test_project_plan_state_matches_persisted_minimal_plan(tmp_path: Path) -> None:
    runner, context = _make_runner(
        tmp_path,
        planner=MinimalPlanner(),
        actuator=MinimalActuator(tool_label="adapter:core.minimal"),
        adapter_label="adapter:core.minimal",
    )
    request = EpisodeRequest(goal=context.task, beliefs=(), context=context)

    runner.run(request)

    events = read_events(context.run_dir)
    projected = project_plan_state(events)
    assert projected is not None

    plan_event = next(event for event in events if event.get("phase") == "plan")
    act_events = [event for event in events if event.get("phase") == "act"]
    assert plan_event["payload"]["source"] == "planner.minimal"
    assert plan_event["payload"]["step_records"][0]["id"] == "step-1"
    assert all(event["payload"]["step_status"] == "done" for event in act_events)
    assert projected.to_dict() == _read_state_plan(context.run_dir)


def test_project_plan_state_preserves_pending_steps_without_step_status_evidence(tmp_path: Path) -> None:
    runner, context = _make_runner(
        tmp_path,
        planner=MinimalPlanner(),
        actuator=_NoMutationActuator(),
        adapter_label="adapter:test",
    )
    request = EpisodeRequest(goal=context.task, beliefs=(), context=context)

    runner.run(request)

    events = read_events(context.run_dir)
    projected = project_plan_state(events)
    assert projected is not None

    act_event = next(event for event in events if event.get("phase") == "act")
    assert "step_status" not in act_event["payload"]
    assert projected.to_dict() == _read_state_plan(context.run_dir)


@pytest.mark.parametrize(
    ("measured_ms", "same_instant"),
    [(None, False), (0, False), (1000, False), (16, True)],
    ids=["automatic", "explicit-zero", "explicit", "equivalent-offset"],
)
def test_delayed_act_keeps_recorded_completion_and_measured_interval(tmp_path, measured_ms, same_instant):
    clock = DeterministicClock(tick_ms=5)

    class Delayed:
        recorded: dict[str, object]

        def execute(self, *, plan, request, state, event_bus):
            action = state.record_action(kind="adapter", tool="demo", input_excerpt="", result_status="ok")
            self.recorded = action.to_dict()
            clock.now()
            later = clock.now()
            if measured_ms is None:
                event_bus.emit_action(action)
            else:
                end = later
                if same_instant:
                    offset = timezone(timedelta(hours=5, minutes=30))
                    end = datetime.fromisoformat(action.timestamp).astimezone(offset)
                measured = CognitiveMetrics(end - timedelta(milliseconds=measured_ms), end, measured_ms)
                event_bus.emit_action(action, metrics=measured)
            return ActuationResult("ok", "done", {}, [], True)

    actuator = Delayed()
    runner, context = _make_runner(
        tmp_path, planner=MinimalPlanner(), actuator=actuator, adapter_label="demo", clock=clock
    )
    runner.run(EpisodeRequest(goal=context.task, beliefs=(), context=context))
    state = json.loads((context.run_dir / "state.json").read_text())
    assert state["outcomes"]["actions"] == [actuator.recorded]
    events = read_events(context.run_dir)
    assert project_actions(events) == state["outcomes"]["actions"]
    (act,) = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    assert act["timestamp"] == act["metrics"]["completed_at"] == actuator.recorded["timestamp"]
    duration = clock.tick_ms if measured_ms is None else measured_ms
    assert act["metrics"]["duration_ms"] == duration
    assert datetime.fromisoformat(act["metrics"]["started_at"]) == (
        datetime.fromisoformat(act["timestamp"]) - timedelta(milliseconds=duration)
    )


def test_action_completion_is_owned_before_emission(tmp_path):
    runner, context = _make_runner(tmp_path, planner=MinimalPlanner(), actuator=MinimalActuator(), adapter_label="demo")
    state = runner._deps.state_repository.init(context)
    end = datetime(2020, 1, 1, tzinfo=timezone.utc)
    measured = CognitiveMetrics(started_at=end - timedelta(milliseconds=2), completed_at=end, duration_ms=2)
    action = state.record_action(kind="adapter", tool="demo", input_excerpt="hello", result_status="ok",
                                 metrics=measured, step_id="", extensions={"x-nested": {"flag": False}})
    before = action.to_dict()
    later = end + timedelta(seconds=1)
    runner._deps.event_bus.emit_action(
        action, metrics=CognitiveMetrics(later - timedelta(milliseconds=7), later, 7)
    )
    events = read_events(context.run_dir)
    assert action.to_dict() == before
    assert events[0]["timestamp"] == end.isoformat()
    assert events[0]["metrics"] == measured.to_dict()
    assert project_actions(events) == [before]
    project_actions(events)[0]["x-nested"]["flag"] = True
    assert not events[0]["payload"]["x-nested"]["flag"]


def test_projection_ignores_synthetic_evidence_and_preserves_absence():
    step = {"id": "one", "kind": "act", "status": "running", "description": "do", "inputs": {}}
    events = [
        {"phase": "plan", "timestamp": "old", "payload": {"steps": ["plan:old"]}},
        {"phase": "plan", "timestamp": "later", "payload": {
            "step_records": [step], "source": "p", "x-meta": {"value": 1}
        }},
        {"phase": "act", "payload": {"action_id": "old", "result_status": "partial"}},
        {"phase": "act", "payload": {"synthetic": True, "step_id": "one", "step_status": "done",
                                      "action_id": "ignored"}},
        {"phase": "plan", "payload": {"synthetic": True, "steps": ["plan:ignored"]}},
    ]
    assert project_plan_state(events).to_dict() == {
        "steps": [step], "source": "p", "updated_at": "later", "x-meta": {"value": 1}
    }
    assert project_actions(events) == [{"id": "old", "result_status": "partial"}]


def test_partial_action_error_keeps_the_emitted_prefix(tmp_path):
    class Partial:
        def execute(self, *, plan, request, state, event_bus):
            for index in range(2):
                action = state.record_action(kind="adapter", tool="demo", input_excerpt="", result_status="ok")
                if index:
                    raise ValueError("failed before second emission")
                event_bus.emit_action(action)

    runner, context = _make_runner(tmp_path, planner=MinimalPlanner(), actuator=Partial(), adapter_label="demo")
    result = runner.run(EpisodeRequest(goal=context.task, beliefs=(), context=context))
    assert result.outcome.status == "error"
    actions = result.state.to_dict()["outcomes"]["actions"]
    assert len(actions) == 1
    assert actions == project_actions(read_events(context.run_dir))
