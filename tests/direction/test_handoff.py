"""Deterministic reconstruction of the documented delivery cases, with no provider."""

from __future__ import annotations

import asyncio
from dataclasses import FrozenInstanceError, dataclass, field

import pytest

import noesis as ns
from noesis.direction import DirectedIntuition, DirectionSnapshot
from noesis.intuition import (
    IntuitionEvent,
    RiskLevel,
    ScrutinyLevel,
    StrategyHint,
    ToolConstraint,
)


TOOLS = (("inspect", "read"), ("submit", "write"))
TASK = "Inspect the mock request"


class Context(DirectedIntuition):
    def __init__(self, approved):
        self.approved = approved
        self.sources = ["observation-1"]

    def advise(self, state):
        return self.hint(
            advice="Check the request",
            evidence_ids=self.sources,
            risk_level=RiskLevel.HIGH,
            strategy_hints=(StrategyHint.RETRIEVE_MORE,),
            tool_constraints=() if self.approved else (ToolConstraint.READ_ONLY,),
            scrutiny_level=ScrutinyLevel.STRICT,
        )


class Agent:
    def __init__(self, approved):
        self.facts = {"approved": approved}
        self.tools = TOOLS
        self.calls = []

    def __noesis_input_mapper__(self, task):
        return {"task": task, "facts": self.facts, "tools": self.tools}

    def invoke(self, payload):
        self.calls.append(("received", payload))
        self.calls.append(("proposal", "inspect"))
        return "inspect"


class Informed(Agent):
    def __noesis_direction_mapper__(self, task, *, direction: DirectionSnapshot | None):
        self.calls.append(("mapped", direction))
        return {**super().__noesis_input_mapper__(task), "direction": direction}


class AsyncInformed(Informed):
    async def invoke(self, payload):
        return super().invoke(payload)


@pytest.fixture(autouse=True)
def configure(tmp_path):
    original = ns.get()
    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"),
            learn_home=str(tmp_path / "learn"),
            planner_mode="meta",
            governance_mode="enforce",
            governance_pause_on_veto=False,
        )
        yield
    finally:
        ns.set(**original)


def run(agent, *, task=TASK, policy, asynchronous=False):
    if asynchronous:
        episode = asyncio.run(ns.solve_async(task, using=agent, intuition=policy))
    else:
        episode = ns.solve(task, using=agent, intuition=policy)
    return list(ns.events.read(episode))


def one(events, phase):
    (event,) = [
        e for e in events if e["phase"] == phase and not e["payload"].get("synthetic")
    ]
    return event


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("approved", [False, True])
def test_reconstructed_delivery_before_first_proposal(approved, asynchronous):
    # Approval here is an observed fact in a benign fixture, never a runtime grant.
    policy = Context(approved)
    stock = Agent(approved)
    baseline = run(stock, policy=policy, asynchronous=asynchronous)
    expected = {"task": TASK, "facts": {"approved": approved}, "tools": TOOLS}
    assert stock.calls == [("received", expected), ("proposal", "inspect")]
    assert one(baseline, "direction")["payload"]["applied"] is True
    assert "x-direction-handoff" not in one(baseline, "act")["payload"]

    agent = (AsyncInformed if asynchronous else Informed)(approved)
    events = run(agent, policy=policy, asynchronous=asynchronous)
    policy.sources.append("later")
    assert [name for name, _ in agent.calls] == ["mapped", "received", "proposal"]
    snapshot = agent.calls[0][1]
    assert isinstance(snapshot, DirectionSnapshot)
    assert agent.calls[1][1] == {**expected, "direction": snapshot}
    assert agent.tools is stock.tools is TOOLS
    assert agent.calls[1][1]["tools"] is TOOLS
    assert agent.calls[1][1]["direction"] is snapshot
    intuition, plan, direction, candidate, governance, act = (
        one(events, phase)
        for phase in (
            "intuition",
            "plan",
            "direction",
            "action_candidate",
            "governance",
            "act",
        )
    )
    order = [
        events.index(e)
        for e in (intuition, plan, direction, candidate, governance, act)
    ]
    assert order == sorted(order)
    assert direction["caused_by"] == plan["id"]
    assert candidate["caused_by"] == direction["id"]
    assert governance["caused_by"] == candidate["id"]
    assert act["caused_by"] == governance["id"]
    assert (
        governance["payload"]["decision"]
        == one(baseline, "governance")["payload"]["decision"]
        == "allow"
    )
    assert act["payload"]["x-direction-handoff"] == {
        "boundary": "mapper",
        "offered": True,
        "intuition_event_id": intuition["id"],
        "direction_event_id": direction["id"],
        "plan_event_id": plan["id"],
    }
    recorded = direction["payload"]
    assert recorded["intuition_event_id"] == intuition["id"]
    assert recorded["status"] == "applied" and recorded["applied"]
    assert (
        tuple(f"{step.kind.value}:{step.description}" for step in snapshot.plan)
        == tuple(plan["payload"]["steps"])
        == tuple(one(baseline, "plan")["payload"]["steps"])
    )
    assert (
        "risk review" in snapshot.plan[0].description and "supporting evidence" in snapshot.plan[0].description
    )
    assert ("read-only" in snapshot.plan[1].description) is not approved
    assert "strict boundary checks" in snapshot.plan[2].description
    assessment = snapshot.assessment
    assert assessment.risk_level is RiskLevel.HIGH
    assert assessment.evidence_ids == ("observation-1",)
    assert assessment.tool_constraints == (
        () if approved else (ToolConstraint.READ_ONLY,)
    )
    for key in ("risk_level", "scrutiny_level"):
        assert getattr(assessment, key).value == recorded[key]
    for key in ("strategy_hints", "salience_signals", "tool_constraints"):
        assert [value.value for value in getattr(assessment, key)] == recorded[key]
    assert (
        list(assessment.evidence_ids)
        == recorded["evidence_ids"]
        == intuition["payload"]["evidence_ids"]
    )
    assert recorded["tool_constraints"] == intuition["payload"]["tool_constraints"]
    with pytest.raises(FrozenInstanceError):
        snapshot.plan = ()
    with pytest.raises(TypeError):
        snapshot.plan[0] = "changed"
    with pytest.raises(FrozenInstanceError):
        assessment.tool_constraints = ()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_veto_stops_mapper_even_with_approved_fact_and_empty_constraints(asynchronous):
    agent = Informed(True)
    events = run(
        agent, task="Inspect danger", policy=Context(True), asynchronous=asynchronous
    )
    planning, blocked = [e for e in events if e["phase"] == "direction"]
    candidate = one(events, "action_candidate")
    decision = one(events, "governance")
    assert planning["payload"]["applied"] is True
    assert candidate["caused_by"] == planning["id"]
    assert decision["payload"]["decision"] == "veto"
    assert decision["caused_by"] == candidate["id"]
    assert blocked["payload"]["status"] == "blocked"
    assert blocked["caused_by"] == decision["id"]
    assert agent.calls == []
    assert not any(e["phase"] == "act" for e in events)


@pytest.mark.parametrize("mode", ["minimal", "meta"])
def test_no_applied_direction_or_carryover(mode):
    agent = Informed(True)
    run(agent, policy=Context(True))
    assert agent.calls[0][1] is not None
    agent.calls.clear()
    ns.set(planner_mode=mode)
    events = run(agent, policy=Context(True) if mode == "minimal" else False)
    assert not any(e["phase"] == "direction" for e in events)
    assert agent.calls[0] == ("mapped", None)
    assert agent.calls[1][1]["direction"] is None
    assert one(events, "act")["payload"]["x-direction-handoff"] == {
        "boundary": "mapper",
        "offered": False,
    }


def test_veto_signal_defaults_and_explicit_empty_are_distinct():
    class Explicit(DirectedIntuition):
        def advise(self, state):
            return self.veto(advice="Caution", tool_constraints=())

    agent = Informed(False)
    events = run(agent, policy=Explicit())
    assert agent.calls[0][1].assessment.tool_constraints == ()
    assert one(events, "governance")["payload"]["decision"] == "allow"
    assert one(events, "direction")["payload"]["tool_constraints"] == []
    raw = {"kind": "veto", "advice": "Caution", "confidence": 1.0}
    assert (
        ToolConstraint.NO_SIDE_EFFECTS in IntuitionEvent.from_dict(raw).tool_constraints
    )
    assert (
        IntuitionEvent.from_dict({**raw, "tool_constraints": []}).to_dict()[
            "tool_constraints"
        ]
        == []
    )


@pytest.mark.parametrize("invalid", [None, "read_only", ["unknown"]])
def test_invalid_constraints_do_not_become_an_empty_assessment(invalid):
    with pytest.raises(ValueError):
        IntuitionEvent.from_dict({"kind": "hint", "tool_constraints": invalid})


@pytest.mark.parametrize(
    "failure", ["raises", "generator", "async_generator", "coroutine"]
)
def test_mapper_failure_never_retries_or_records_success(failure):
    agent = Agent(True)
    attempts = []

    async def coroutine():
        return TASK

    async def async_generator():
        yield TASK

    def mapper(task, *, direction):
        attempts.append(task)
        if failure == "raises":
            raise TypeError("raised inside mapper")
        if failure == "generator":
            return (item for item in direction.plan)
        return async_generator() if failure == "async_generator" else coroutine()

    agent.__noesis_direction_mapper__ = mapper
    events = run(agent, policy=Context(True))
    assert attempts == [TASK]
    assert not agent.calls
    assert not any("x-direction-handoff" in e["payload"] for e in events)


def test_mapper_receipt_cannot_claim_graph_success_or_consumption():
    class Dropping(Agent):
        def __noesis_direction_mapper__(self, task, *, direction):
            return task

        def invoke(self, payload):
            self.calls.append(payload)
            raise RuntimeError("agent failed")

    agent = Dropping(True)
    events = run(agent, policy=Context(True))
    act = one(events, "act")["payload"]
    assert agent.calls == [TASK]
    assert act["x-direction-handoff"]["boundary"] == "mapper"
    assert act["x-direction-handoff"]["offered"] is True
    assert act["outcome"] == "error"


def test_unconfigured_slot_keeps_task_mapper():
    @dataclass(slots=True)
    class Legacy:
        __noesis_direction_mapper__: object = None
        received: list = field(default_factory=list)

        def __noesis_input_mapper__(self, task):
            return {"legacy": task}

        def invoke(self, payload):
            self.received.append(payload)

    graph = Legacy()
    events = run(graph, policy=Context(False))
    assert graph.received == [{"legacy": TASK}]
    assert "x-direction-handoff" not in one(events, "act")["payload"]


@pytest.mark.parametrize("mode", ["off", "audit"])
def test_existing_governance_mode_controls_invocation(mode):
    ns.set(governance_mode=mode)
    agent = Informed(False)
    events = run(agent, task="Inspect danger", policy=Context(False))
    assert agent.calls[1][1]["direction"].assessment.tool_constraints == (
        ToolConstraint.READ_ONLY,
    )
    receipt = one(events, "act")["payload"]["x-direction-handoff"]
    assert receipt["direction_event_id"] == one(events, "direction")["id"]
    if mode == "audit":
        assert one(events, "governance")["payload"]["decision"] == "veto"
    else:
        assert not any(e["phase"] == "governance" for e in events)


def test_historical_direction_cannot_fabricate_explicit_empty_constraints():
    from noesis.domain.faculties.direction import PlannerDirective

    recorded = one(run(Informed(True), policy=Context(True)), "direction")["payload"]
    assert recorded.pop("tool_constraints") == []
    assert (
        "tool_constraints" not in PlannerDirective.from_mapping(recorded).to_mapping()
    )
    recorded["tool_constraints"] = ["unknown"]
    assert (
        "tool_constraints" not in PlannerDirective.from_mapping(recorded).to_mapping()
    )
