"""Guidance continuity across checkpoint and resume.

Target path: tests/direction/test_handoff_resume.py

A run that pauses before Act and later resumes must hand the acting graph the
same applied Direction a never-paused run would have handed it. Continuity is
advisory input only: it must not grant, widen or bypass execution authority.

Governance stays in enforce mode with pause-on-veto for every test. The review
gate below stands in for an external reviewer whose decision changes between
pause and resume. The mode, failure policy and tool declarations never change.
"""

from __future__ import annotations

import pytest

import noesis as ns
from noesis.direction import DirectedIntuition, DirectionSnapshot
from noesis.governance import GovernanceDecision, GovernanceResult, PreActGovernor
from noesis.intuition import RiskLevel, ScrutinyLevel, StrategyHint, ToolConstraint


TOOLS = (("inspect", "read"), ("submit", "write"))
TASK = "Inspect the mock request"
STEERING_FIELDS = (
    "risk_level",
    "salience_signals",
    "strategy_hints",
    "tool_constraints",
    "scrutiny_level",
    "evidence_ids",
)


class Context(DirectedIntuition):
    def __init__(self):
        self.advised = 0

    def advise(self, state):
        self.advised += 1
        return self.hint(
            advice="Check the request",
            evidence_ids=["observation-1"],
            risk_level=RiskLevel.HIGH,
            strategy_hints=(StrategyHint.RETRIEVE_MORE,),
            tool_constraints=(ToolConstraint.READ_ONLY,),
            scrutiny_level=ScrutinyLevel.STRICT,
        )


class Informed:
    def __init__(self):
        self.tools = TOOLS
        self.mapped = []
        self.invoked = 0

    def __noesis_direction_mapper__(self, task, *, direction: DirectionSnapshot | None):
        self.mapped.append(direction)
        return {"task": task, "tools": self.tools, "direction": direction}

    def invoke(self, payload):
        self.invoked += 1
        return "inspect"


class ReviewGate(PreActGovernor):
    """Vetoes until an external review is recorded, then defers to the stock rules."""

    reviewed = False

    def evaluate(self, *, goal, plan):
        if type(self).reviewed:
            return super().evaluate(goal=goal, plan=plan)
        return GovernanceResult(
            decision=GovernanceDecision.VETO,
            rule_id="test.review_required",
            score=1.0,
            message="review required",
            policy_id=self.policy_id,
            policy_version=self.policy_version,
            policy_kind=self.policy_kind,
            details={},
        )


ENFORCEMENT = {
    "governance_mode": "enforce",
    "governance_pause_on_veto": True,
    "governance_failure_policy": "fail_closed",
}


@pytest.fixture(autouse=True)
def configure(tmp_path, monkeypatch):
    monkeypatch.setattr("noesis.core.PreActGovernor", ReviewGate)
    ReviewGate.reviewed = False
    original = ns.get()
    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"),
            learn_home=str(tmp_path / "learn"),
            planner_mode="meta",
            learn_mode="off",
            **ENFORCEMENT,
        )
        yield
    finally:
        ReviewGate.reviewed = False
        ns.set(**original)


def read(episode):
    return list(ns.events.read(episode))


def one(events, phase, **payload):
    (event,) = [
        e
        for e in events
        if e["phase"] == phase
        and not e["payload"].get("synthetic")
        and all(e["payload"].get(k) == v for k, v in payload.items())
    ]
    return event


def phases(events):
    return [e["phase"] for e in events]


def decisions(events):
    return [e["payload"]["decision"] for e in events if e["phase"] == "governance"]


def enforcement():
    current = ns.get()
    return {key: str(getattr(current[key], "value", current[key])) for key in ENFORCEMENT}


def control_snapshot():
    """What a run that never pauses hands the mapper for the same inputs."""
    ReviewGate.reviewed = True
    agent = Informed()
    ns.solve(TASK, using=agent, intuition=Context())
    ReviewGate.reviewed = False
    (snapshot,) = agent.mapped
    assert isinstance(snapshot, DirectionSnapshot)
    return snapshot


def paused_run(policy):
    agent = Informed()
    episode = ns.solve(TASK, using=agent, intuition=policy)
    events = read(episode)
    assert decisions(events) == ["veto"]
    assert agent.mapped == [] and agent.invoked == 0
    assert "act" not in phases(events)
    (checkpoint,) = [e for e in events if e.get("event_type") == "run.checkpoint"]
    return episode, events, checkpoint["payload"]["checkpoint_id"]


def test_recorded_events_suffice_to_rebuild_the_snapshot():
    # The trace alone carries the applied plan and every steering field, so a
    # restore needs neither a planner call nor a second Intuition assessment.
    expected = control_snapshot()
    _, events, _ = paused_run(Context())

    plan = one(events, "plan")["payload"]
    direction = one(events, "direction", applied=True)
    # Accept either plan shape: "kind:description" strings or typed steps.
    live_plan = tuple(
        step if isinstance(step, str) else f"{step.kind.value}:{step.description}"
        for step in expected.plan
    )
    assert tuple(plan["steps"]) == live_plan
    assert (
        tuple(f"{step['kind']}:{step['description']}" for step in plan["step_records"])
        == live_plan
    )
    for name in STEERING_FIELDS:
        live = getattr(expected.assessment, name)
        live = [getattr(v, "value", v) for v in live] if isinstance(live, tuple) else live.value
        assert direction["payload"][name] == live, name
    assert direction["payload"]["intuition_event_id"] == one(events, "intuition")["id"]
    assert direction["caused_by"] == one(events, "plan")["id"]


def test_resume_with_veto_in_force_never_reaches_the_mapper():
    # Authority guard. Restoring guidance must not turn resume into a way past
    # an enforced veto. This passes today and must keep passing after the fix.
    episode, before, checkpoint = paused_run(Context())

    agent = Informed()
    ns.resume_run(episode, checkpoint_id=checkpoint, using=agent)

    after = read(episode)
    assert enforcement() == {k: str(v) for k, v in ENFORCEMENT.items()}
    assert decisions(after) == ["veto", "veto"]
    assert agent.mapped == [] and agent.invoked == 0
    assert "act" not in phases(after)
    assert after[: len(before)] == before


def test_resume_restores_recorded_direction_under_unchanged_enforcement():
    expected = control_snapshot()
    policy = Context()
    episode, before, checkpoint = paused_run(policy)
    intuition = one(before, "intuition")
    plan = one(before, "plan")
    direction = one(before, "direction", applied=True)

    ReviewGate.reviewed = True  # the external review; no setting changes
    agent = Informed()
    ns.resume_run(episode, checkpoint_id=checkpoint, using=agent)

    after = read(episode)
    resumed = after[len(before):]

    # Authority is unchanged and exercised: enforce mode evaluated the resumed
    # action and allowed it before Act. This is not a governance bypass.
    assert enforcement() == {k: str(v) for k, v in ENFORCEMENT.items()}
    assert after[: len(before)] == before
    assert decisions(after) == ["veto", "allow"]
    allow = one(resumed, "governance", decision="allow")
    act = one(resumed, "act")
    assert resumed.index(allow) < resumed.index(act)
    assert agent.invoked == 1
    assert agent.tools is TOOLS

    # Continuity came from the record, not from thinking again.
    assert policy.advised == 1
    assert not {"observe", "intuition", "interpret", "plan"} & set(phases(resumed))

    # The defect: the resumed graph is handed None instead of the applied Direction.
    assert agent.mapped == [expected]

    # The receipt must point at the original lineage, not at resume-time events.
    receipt = act["payload"]["x-direction-handoff"]
    assert receipt.get("offered", receipt.get("delivered")) is True
    assert receipt["direction_event_id"] == direction["id"]
    assert receipt["plan_event_id"] == plan["id"]
    assert receipt["intuition_event_id"] == intuition["id"]
