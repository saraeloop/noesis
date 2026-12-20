"""Public solve, checkpoint and continuation with a deterministic mock agent."""

from copy import deepcopy
from dataclasses import FrozenInstanceError
import json
from pathlib import Path
from uuid import uuid4

import pytest

import noesis as ns
from noesis import approvals
from noesis.cli.view_models import _validate_payloads
from noesis.direction import DirectedIntuition, DirectionStep
from noesis.domain.state import PlanKind
from noesis.intuition import RiskLevel, ToolConstraint
from noesis.usecases.direction_handoff import recorded_handoff


TASK = "Inspect danger: status: pending"
TOOLS = (("inspect", "read"), ("submit", "write"))


class Policy(DirectedIntuition):
    def __init__(self, constraints):
        self.constraints = constraints
        self.calls = 0

    def advise(self, state):
        self.calls += 1
        return self.hint(
            advice="Inspect the facts",
            risk_level=RiskLevel.HIGH,
            tool_constraints=self.constraints,
            evidence_ids=["fact-1"],
        )


class Agent:
    tools = TOOLS

    def __init__(self):
        self.mapped = []
        self.inputs = []

    def __noesis_direction_mapper__(self, task, *, direction):
        self.mapped.append(direction)
        return task, self.tools, direction

    def invoke(self, payload):
        self.inputs.append(payload)
        return "inspect"


@pytest.fixture(autouse=True)
def settings(tmp_path):
    original = ns.get()
    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"),
            learn_home=str(tmp_path / "learn"),
            planner_mode="meta",
            governance_mode="enforce",
            governance_pause_on_veto=True,
        )
        yield
    finally:
        ns.set(**original)


def checkpoint(episode):
    return [
        e["payload"]["checkpoint_id"]
        for e in ns.events.read(episode)
        if e.get("event_type") == "run.checkpoint"
    ][-1]


def issues(episode, events):
    root = Path(ns.paths(episode)["dir"])
    return _validate_payloads(
        ns.summary.read(episode),
        events,
        validate=True,
        schema_override=None,
        state=json.loads((root / "state.json").read_text()),
        final=json.loads((root / "final.json").read_text()),
    )


def concrete(events):
    (act,) = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    return act


@pytest.mark.parametrize("constraints", [(), (ToolConstraint.READ_ONLY,)])
@pytest.mark.parametrize("mode", ["audit", "off"])
def test_original_guidance_survives_repeated_veto_and_current_governance(constraints, mode, monkeypatch):
    from noesis.domain.planner.meta import MetaPlanner
    from noesis.domain.planner.minimal import MinimalPlanner

    # Control receives the same inputs in an uninterrupted invocation.
    ns.set(governance_mode=mode)
    control = Agent()
    ns.solve(TASK, using=control, intuition=Policy(constraints))
    (expected,) = control.mapped
    assert expected.assessment.tool_constraints == constraints
    assert isinstance(expected.plan[1], DirectionStep)
    assert expected.plan[1].kind is PlanKind.ACT
    assert expected.plan[1].description.endswith(TASK)

    ns.set(governance_mode="enforce")
    policy = Policy(constraints)
    agent = Agent()
    episode = ns.solve(TASK, using=agent, intuition=policy)
    first = checkpoint(episode)
    assert agent.mapped == agent.inputs == []
    with pytest.raises(approvals.ApprovalDecisionBindingError):
        approvals.pending_review(episode)

    def forbidden(*args, **kwargs):
        pytest.fail("continuation must not plan again")

    monkeypatch.setattr(MinimalPlanner, "build_plan", forbidden)
    monkeypatch.setattr(MetaPlanner, "propose", forbidden)
    assert ns.resume_run(episode, checkpoint_id=first, using=agent) == episode
    second = checkpoint(episode)
    assert second != first and agent.mapped == agent.inputs == []
    ns.set(governance_mode=mode, planner_mode="minimal")
    assert ns.resume_run(episode, checkpoint_id=second, using=agent) == episode
    assert policy.calls == 1
    (snapshot,) = agent.mapped
    assert snapshot == expected
    assert agent.inputs == [(TASK, TOOLS, expected)]
    assert agent.inputs[0][1] is TOOLS
    with pytest.raises(FrozenInstanceError):
        snapshot.plan[0].description = "replace"
    with pytest.raises(FrozenInstanceError):
        snapshot.assessment.tool_constraints = ()

    events = list(ns.events.read(episode))
    assert all(e["episode_id"] == episode for e in events)
    (plan,) = [e for e in events if e["phase"] == "plan"]
    (intuition,) = [e for e in events if e["phase"] == "intuition"]
    (direction,) = [e for e in events if e["phase"] == "direction" and e["payload"]["applied"]]
    assert direction["caused_by"] == plan["id"]
    assert direction["payload"]["intuition_event_id"] == intuition["id"]
    assert direction["payload"]["tool_constraints"] == [c.value for c in constraints]
    assert [(s.id, s.kind.value, s.description) for s in snapshot.plan] == [
        (s["id"], s["kind"], s["description"]) for s in plan["payload"]["step_records"]
    ]
    act = concrete(events)
    assert act["payload"]["x-direction-handoff"] == {
        "boundary": "mapper",
        "offered": True,
        "plan_event_id": plan["id"],
        "intuition_event_id": intuition["id"],
        "direction_event_id": direction["id"],
    }
    resumes = [e for e in events if e.get("event_type") == "run.resume"]
    assert len(resumes) == 2
    verdicts = [e for e in events if e["phase"] == "governance"]
    assert [e["payload"]["enforced"] for e in verdicts] == [True, True] + ([False] if mode == "audit" else [])
    if mode == "audit":
        assert verdicts[-1]["payload"]["decision"] == "veto"
        assert act["caused_by"] == verdicts[-1]["id"]
        candidate = [e for e in events if e["phase"] == "action_candidate"][-1]
        assert candidate["caused_by"] == resumes[-1]["id"]
    else:
        assert act["caused_by"] == resumes[-1]["id"]
    assert issues(episode, events) == []
    # Swapping in an earlier pair of internally consistent checkpoint fields
    # must not validate a later attempt.
    resumes[-1]["payload"].update(resumes[0]["payload"])
    assert issues(episode, events)


@pytest.mark.parametrize(
    "missing", ["tool_constraints", "strategy_hints", "intuition_event_id", "risk_level"]
)
def test_sparse_evidence_before_checkpoint_offers_none(missing, monkeypatch):
    from noesis.interfaces.observability import RuntimeEventBus

    emit = RuntimeEventBus.emit_direction_payload

    def sparse(self, *, payload, **kwargs):
        if payload.get("applied"):
            payload = dict(payload)
            payload.pop(missing)
        return emit(self, payload=payload, **kwargs)

    monkeypatch.setattr(RuntimeEventBus, "emit_direction_payload", sparse)
    agent = Agent()
    episode = ns.solve(TASK, using=agent, intuition=Policy(()))
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=checkpoint(episode), using=agent)
    assert agent.mapped == [None]
    events = list(ns.events.read(episode))
    assert concrete(events)["payload"]["x-direction-handoff"] == {"boundary": "mapper", "offered": False}
    assert issues(episode, events) == []


def test_legacy_mapper_continues_without_guidance_or_receipt():
    class Legacy(Agent):
        __noesis_direction_mapper__ = None

        def __noesis_input_mapper__(self, task):
            return {"task": task}

    agent = Legacy()
    episode = ns.solve(TASK, using=agent, intuition=Policy(()))
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=checkpoint(episode), using=agent)
    assert agent.inputs == [{"task": TASK}]
    assert "x-direction-handoff" not in concrete(ns.events.read(episode))["payload"]


def test_mapper_failure_after_resume_has_no_receipt_or_retry():
    class Failing(Agent):
        def __noesis_direction_mapper__(self, task, *, direction):
            self.mapped.append(direction)
            raise TypeError("failure inside mapper")

    agent = Failing()
    episode = ns.solve(TASK, using=agent, intuition=Policy(()))
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=checkpoint(episode), using=agent)
    assert len(agent.mapped) == 1 and agent.mapped[0] is not None
    assert not agent.inputs
    assert not any("x-direction-handoff" in e["payload"] for e in ns.events.read(episode))


def test_strict_receipt_and_lineage_checks():
    agent = Agent()
    episode = ns.solve(TASK, using=agent, intuition=Policy(()))
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=checkpoint(episode), using=agent)
    events = list(ns.events.read(episode))
    assert not issues(episode, events)
    original = concrete(events)["payload"]["x-direction-handoff"]
    legacy = deepcopy(events)
    receipt = concrete(legacy)["payload"]["x-direction-handoff"]
    receipt["delivered"] = receipt.pop("offered")
    assert not issues(episode, legacy)
    for overrides in (
        {"boundary": "agent"},
        {"offered": 1},
        {"offered": False},
        {"delivered": True},
        {"plan_event_id": original["direction_event_id"]},
        {"direction_event_id": str(uuid4())},
        {"intuition_event_id": original["plan_event_id"]},
        {"agent_consumed": True},
    ):
        changed = deepcopy(events)
        concrete(changed)["payload"]["x-direction-handoff"].update(overrides)
        assert issues(episode, changed), overrides
    for key in ("plan_event_id", "intuition_event_id", "direction_event_id"):
        changed = deepcopy(events)
        del concrete(changed)["payload"]["x-direction-handoff"][key]
        assert issues(episode, changed), key
    for phase in ("direction", "action_candidate", "runtime"):
        changed = deepcopy(events)
        concrete(changed)["caused_by"] = [
            e
            for e in events
            if e["phase"] == phase and (phase != "runtime" or e.get("event_type") == "run.resume")
        ][-1]["id"]
        assert issues(episode, changed)
    changed = deepcopy(events)
    next(e for e in changed if e.get("event_type") == "run.resume").pop("caused_by")
    assert issues(episode, changed)
    changed = deepcopy(events)
    for e in changed:
        if e.get("event_type") in ("run.resume", "run.checkpoint"):
            e["payload"].pop("checkpoint_id")
    assert issues(episode, changed)


def test_untrusted_source_links_and_malformed_values_are_never_coerced():
    episode = ns.solve(TASK, using=Agent(), intuition=Policy(()))
    events = list(ns.events.read(episode))
    assert recorded_handoff(events, episode) is not None
    assert recorded_handoff(events, "different-episode") is None
    for phase, key, invalid in (
        ("direction", "tool_constraints", ["bad"]),
        ("direction", "tool_constraints", ["read_only"]),
        ("direction", "risk_level", "critical"),
        ("direction", "strategy_hints", None),
        ("direction", "evidence_ids", [{}]),
        ("plan", "step_records", []),
        ("plan", "steps", ["meta:start"]),
        ("intuition", "evidence_ids", ["another-fact"]),
    ):
        changed = deepcopy(events)
        next(e for e in changed if e["phase"] == phase)["payload"][key] = invalid
        assert recorded_handoff(changed, episode) is None, (phase, key)
    for phase in ("intuition", "interpret", "plan", "direction"):
        changed = deepcopy(events)
        source = next(e for e in changed if e["phase"] == phase)
        source["episode_id"] = "other"
        assert recorded_handoff(changed, episode) is None
        source["episode_id"] = episode
        assert recorded_handoff([*changed, source], episode) is None


@pytest.mark.parametrize("graph", [True, False])
def test_deterministic_multi_pause_keeps_distinct_ids_and_records_success(tmp_path, graph):
    from noesis.runtime.session import SessionBuilder

    session = (
        SessionBuilder()
        .with_determinism(
            clock=ns.DeterministicClock(),
            rng=ns.DeterministicRNG(seed=3021),
            episode_timestamp_ms=1922222222222,
        )
        .build()
    )
    session.configure(
        runs_dir=str(tmp_path / "runs"),
        learn_home=str(tmp_path / "learn"),
        planner_mode="meta",
        governance_mode="enforce",
        governance_pause_on_veto=True,
    )
    agent = Agent()
    if graph:
        episode = session.solve(task=TASK, using=agent, intuition=Policy(()))
    else:
        episode = session.run(task=TASK, intuition=Policy(()))
    for mode in ("enforce", "enforce", "audit"):
        assert not agent.mapped
        session.configure(governance_mode=mode)
        session.resume_run(episode, checkpoint_id=checkpoint(episode), using=agent if graph else None)
    events = list(ns.events.read(episode))
    assert len({e["id"] for e in events}) == len(events)
    if graph:
        assert len(agent.inputs) == 1 and agent.inputs[0][2].assessment.tool_constraints == ()
        assert concrete(events)["payload"]["x-direction-handoff"]["offered"] is True
    assert next(e["payload"]["status"] for e in events if e["phase"] == "terminate") == "ok"
    assert not issues(episode, events)
