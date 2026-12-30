from __future__ import annotations

from pathlib import Path

import pytest

from noesis import events as runtime_events
from noesis.domain.faculties.hooks import validate_event_hooks, validate_hook_sequence
from noesis.domain.planner.meta import MetaPlanner
from noesis.domain.planner.minimal import MinimalActuator, MinimalPlanner
from noesis.domain.state import LineageTracker
from noesis.governance import GovernanceMode, PreActGovernor
from noesis.infrastructure.state_repository import EpisodeContext, RuntimeStateRepository
from noesis.interfaces.observability import RuntimeEventBus
from noesis.runtime.clock import RuntimeClock
from noesis.runtime.events_emitter import CognitiveEventEmitter
from noesis.trace.events import read_events
from noesis.usecases.episode_runner import (
    EpisodeDependencies,
    EpisodeInstrumentation,
    EpisodeRequest,
    EpisodeRunner,
)


def test_validate_hook_sequence_accepts_good_ordering() -> None:
    sequence = [
        "observe",
        "intuition",
        "interpret",
        "plan",
        "direction",
        "action_candidate",
        "governance",
        "terminate",
        "insight",
        "memory",
    ]
    validate_hook_sequence(sequence)


def test_validate_hook_sequence_rejects_bad_ordering() -> None:
    with pytest.raises(ValueError):
        validate_hook_sequence(["observe", "governance", "direction", "terminate"])
    with pytest.raises(ValueError):
        validate_hook_sequence(["observe", "plan", "act", "interpret"])
    with pytest.raises(ValueError):
        validate_hook_sequence(["observe", "direction", "governance", "action_candidate", "act"])


def test_enforce_veto_orders_blocked_direction_after_governance(tmp_path: Path) -> None:
    run_dir = tmp_path / "run-order"
    run_dir.mkdir()
    context = EpisodeContext(
        run_dir=run_dir,
        episode_id="hook-order-ep",
        seed=0,
        task="Danger operation",
        tags={},
        adapter_label="adapter:core.minimal",
        started_at="2025-01-01T00:00:00Z",
    )
    state_repo = RuntimeStateRepository(context=context)
    lineage = LineageTracker()
    clock = RuntimeClock()
    emitter = CognitiveEventEmitter(run_dir=context.run_dir)
    event_bus = RuntimeEventBus(
        context=context,
        emitter=emitter,
        lineage=lineage,
        clock=clock,
    )
    deps = EpisodeDependencies(
        planner=MinimalPlanner(),
        actuator=MinimalActuator(tool_label=context.adapter_label),
        event_bus=event_bus,
        state_repository=state_repo,
        direction_planner=MetaPlanner(),
        governance_policy=PreActGovernor(),
        governance_mode=GovernanceMode.ENFORCE,
    )
    instrumentation = EpisodeInstrumentation(clock=clock, emitter=emitter, lineage=lineage, hooks=())
    runner = EpisodeRunner(deps, instrumentation=instrumentation)

    runtime_events.start(run_dir, context.episode_id, {"task": context.task, "seed": context.seed})
    request = EpisodeRequest(goal=context.task, beliefs=(), context=context)
    result = runner.run(request)
    assert result.outcome.status == "vetoed"

    recorded = read_events(run_dir)
    phases = [evt.get("phase") for evt in recorded if isinstance(evt.get("phase"), str)]
    validate_event_hooks(recorded)
    assert "direction" in phases and "governance" in phases
    assert phases.index("action_candidate") < phases.index("governance") < phases.index("direction")
    assert "act" not in phases
    terminate = [evt for evt in recorded if evt.get("phase") == "terminate"]
    assert terminate and terminate[-1]["payload"]["status"] == "vetoed"


@pytest.mark.parametrize("damage", [
    "audit", "error", "unrelated", "duplicate", "forward", "late planning", "applied",
    "candidate parent", "decision parent", "older attempt", "interrupt parent", "wrong rule",
])
def test_only_current_veto_can_explain_blocked_direction(damage):
    events = [
        {"id": "old", "phase": "governance", "episode_id": "ep"},
        {"id": "resume", "phase": "runtime", "event_type": "run.resume", "episode_id": "ep"},
        {"id": "candidate", "phase": "action_candidate", "caused_by": "resume", "episode_id": "ep"},
        {"id": "decision", "phase": "governance", "caused_by": "candidate", "episode_id": "ep",
         "payload": {"decision": "veto", "enforced": True, "mode": "enforce", "rule_id": "rule", "policy_id": "policy"}},
        {"id": "block", "phase": "direction", "caused_by": "decision", "episode_id": "ep",
         "payload": {"reason": "governance_veto", "status": "blocked", "applied": False,
                     "rule_id": "rule", "policy_id": "policy"}},
        {"id": "interrupt", "phase": "runtime", "event_type": "run.interrupt",
         "caused_by": "decision", "episode_id": "ep"},
    ]
    validate_event_hooks(events)
    if damage == "audit":
        events[3]["payload"]["mode"] = "audit"
    elif damage == "error":
        events[3]["payload"]["error"] = {}
    elif damage == "unrelated":
        events[4]["caused_by"] = "resume"
    elif damage == "duplicate":
        events[0]["id"] = "decision"
    elif damage == "forward":
        events[4]["caused_by"] = "interrupt"
    elif damage == "late planning":
        events.append({"phase": "direction", "payload": {"status": "applied"}})
    elif damage == "applied":
        events[4]["payload"]["applied"] = True
    elif damage == "candidate parent":
        events[2]["caused_by"] = "old"
    elif damage == "decision parent":
        events[3]["caused_by"] = "resume"
    elif damage == "older attempt":
        events[4]["caused_by"] = "old"
    elif damage == "interrupt parent":
        events[5]["caused_by"] = "block"
    elif damage == "wrong rule":
        events[4]["payload"]["rule_id"] = "different"
    with pytest.raises(ValueError):
        validate_event_hooks(events)


@pytest.mark.parametrize("damage", [
    "intervening allow", "early interrupt", "second interrupt", "late interrupt", "planning cycle",
    "runtime candidate", "runtime governance", "fake interrupt", "fake resume", "wrong version",
])
def test_veto_requires_the_exact_parent_role(tmp_path, damage):
    import noesis as ns

    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path), governance_mode="enforce", governance_pause_on_veto=True)
    with ns.session_provider().use(session):
        episode = ns.run("Danger", intuition=False)
        events = list(ns.events.read(episode))
    validate_event_hooks(events)
    candidate, = [e for e in events if e["phase"] == "action_candidate"]
    decision, = [e for e in events if e["phase"] == "governance"]
    interrupt, = [e for e in events if e.get("event_type") == "run.interrupt"]
    extra = {"id": "extra", "episode_id": episode, "caused_by": candidate["id"]}
    if damage == "intervening allow":
        events.insert(events.index(decision), {
            **decision, **extra, "payload": {**decision["payload"], "decision": "allow", "enforced": False},
        })
        decision["caused_by"] = extra["id"]
    elif damage == "early interrupt":
        events.insert(events.index(decision), {**interrupt, **extra})
        decision["caused_by"] = extra["id"]
    elif damage == "second interrupt":
        events.insert(events.index(interrupt), {**interrupt, "id": extra["id"]})
    elif damage == "late interrupt":
        events.insert(events.index(interrupt), {**extra, "phase": "terminate", "payload": {"status": "vetoed"}})
    elif damage == "runtime candidate":
        candidate.update(phase="runtime", event_type="action_candidate", payload={})
    elif damage == "runtime governance":
        decision.update(phase="runtime", event_type="governance")
    elif damage == "fake interrupt":
        interrupt.update(phase="run.interrupt", event_type="unrelated")
    elif damage == "fake resume":
        decision["caused_by"] = "foreign"
        events.append({**extra, "phase": "run.resume", "event_type": "other"})
    elif damage == "wrong version":
        block, = [e for e in events if e["phase"] == "direction"]
        block["payload"]["policy_version"] = "wrong"
    else:
        events.insert(events.index(candidate), {**extra, "phase": "direction", "payload": {"status": "applied"}})
        candidate["caused_by"] = extra["id"]
    with pytest.raises(ValueError):
        validate_event_hooks(events)
