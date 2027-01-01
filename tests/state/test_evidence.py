"""Compare each state writer boundary with only its own evidence prefix."""

import asyncio
from collections import Counter
from math import ceil
from statistics import mean
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys

import jsonschema
import pytest

import noesis as ns
from noesis import approvals
from noesis.domain.planner.minimal import MinimalPlanner
from noesis.runtime.plan_projection import project_plan_state
from noesis.runtime.state_projection import project_actions, project_state_projection


ROOT = Path(__file__).resolve().parents[2]
STATE = json.loads((ROOT / "noesis/state/state.schema.json").read_text())
SUMMARY = json.loads((ROOT / "docs/schema/summary/1.3.0.json").read_text())


@pytest.fixture(autouse=True)
def isolated(tmp_path):
    original = ns.get()
    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"),
            learn_home=str(tmp_path / "learn"),
            governance_mode="enforce",
            governance_pause_on_veto=True,
            learn_mode="off",
        )
        yield
    finally:
        ns.set(**original)


def _read(root, name):
    return json.loads((root / name).read_text())


def _assert_snapshot(state, events, process, tags, mode, terminal):
    start = events[0]
    assert start["phase"] == "start"
    # Wall-clock state retains Z while the envelope serializes the same instant in UTC.
    assert start["timestamp"].endswith("+00:00")
    assert all(e["episode_id"] == start["episode_id"] for e in events)
    plan = project_plan_state(events)
    assert plan is not None
    projection = project_state_projection(events)
    assert projection is not None
    links = {"events": "events.jsonl", "learn": "learn.jsonl"}
    if terminal:
        links.update(summary="summary.json", manifest="manifest.json")
    else:
        assert projection.status == "interrupted"
    assert projection.links == links
    actions = []
    for event in events:
        payload = event["payload"]
        if event["phase"] != "act" or payload.get("synthetic"):
            continue
        assert event["timestamp"] == event["metrics"]["completed_at"]
        action = {key: payload[key] for key in ("kind", "tool", "input_excerpt", "result_status")}
        action.update(id=payload["action_id"], timestamp=event["timestamp"])
        for key, value in payload.items():
            if key in {"step_id", "provenance", "result_artifacts"} or key.startswith("x-"):
                action[key] = value
        actions.append(action)
    assert project_actions(events) == actions
    expected = {
        "version": "1.0",
        "state_schema_version": "1.0.0",
        "episode": {
            "id": start["episode_id"],
            "seed": start["payload"]["seed"],
            "started_at": start["timestamp"].removesuffix("+00:00") + "Z",
            "tags": tags,
            "intuition_mode": mode,
            "using": start["payload"]["using"].removeprefix("adapter:"),
        },
        "process": process,
        "goal": {"task": start["payload"]["task"], "type": "task"},
        "beliefs": [],
        "memory": {"facts": [], "scratchpad": ""},
        "plan": plan.to_dict(),
        "links": links,
        "outcomes": {
            "status": projection.status if terminal else "partial",
            "summary": projection.summary,
            "metrics": projection.metrics,
            "actions": actions,
        },
    }
    assert json.dumps(state, sort_keys=True) == json.dumps(expected, sort_keys=True)
    jsonschema.validate(state, STATE, format_checker=jsonschema.FormatChecker())


def _assert_rollups(root, events, summary):
    """Freeze summary 1.3.0 / insight 1.0.0 writer semantics, including historical defaults."""
    end = max(i for i, e in enumerate(events) if e.get("event_type") == "run.state_projection")
    prefix = events[: end + 1]
    phases = Counter(e["phase"] for e in prefix)
    plans = [e["payload"] for e in prefix if e["phase"] == "plan" and not e["payload"].get("synthetic")]
    acts = [e for e in prefix if e["phase"] == "act" and not e["payload"].get("synthetic")]
    directions = [e["payload"] for e in prefix if e["phase"] == "direction"]
    applied = [d for d in directions if d.get("applied") and d.get("status") != "blocked"]
    rejected = [d for d in directions if d not in applied]
    vetoes = [e for e in prefix if e["phase"] == "governance" and e["payload"]["decision"] == "veto"]
    enforced = [e for e in vetoes if e["payload"].get("enforced") and not e["payload"].get("error")]
    audit = sum(e["payload"]["mode"] == "audit" for e in vetoes)
    termination = next(e for e in reversed(prefix) if e["phase"] == "terminate")
    total = len(plans[-1]["steps"])
    adherence = len(acts) / total if total else float(bool(acts))
    timing = {
        e["phase"]: max(1, ceil(e["metrics"]["duration_ms"]))
        for e in prefix
        if e["phase"] in {"observe", "interpret", "plan", "act", "reflect"} and e.get("metrics")
    }
    tools = {e["payload"]["tool"] for e in acts if e["payload"].get("tool")}
    insight = {
        "schema_version": "1.0.0",
        "phase_ms": timing,
        "plan_adherence": round(adherence, 4),
        "tool_coverage": float(len(tools)),
        "veto_count": len(enforced),
        "would_veto_count": audit,
        "success": termination["payload"]["status"] == "ok",
        "branching_factor": float(len(directions)),
        "plan_revisions": sum(d.get("status") == "applied" for d in directions),
    }
    assert summary["insight"]["metrics"] == insight
    histogram = [0] * 10
    for d in directions:
        histogram[max(0, min(9, int(d.get("confidence", 0) * 10)))] += 1
    reasons = Counter(d.get("reason", "unknown") for d in directions)
    proposals = [
        proposal
        for line in (root / "learn.jsonl").read_text().splitlines()
        for proposal in json.loads(line)["payload"]["proposal"]
    ]
    expected = {
        **insight,
        "plan_adherence": adherence,
        "branching_factor": 0.0,
        "plan_revisions": 0,
        "act_count": len(acts),
        "steps": len(acts),
        "ideal_steps": 0,
        "plan_total": total,
        "plan_count": len(plans),
        "reflect_count": phases["reflect"],
        "interpret_count": phases["interpret"],
        "intuition_events": phases["intuition"],
        "direction_events": len(directions),
        "direction_applied": len(applied),
        "direction_applied_rate": len(applied) / max(1, len(directions)),
        "direction_vetoed": sum(d.get("status") == "blocked" for d in directions),
        "governance_vetoed": len(enforced),
        "governance_would_vetoed": audit,
        "learn_proposals": len(proposals),
        "learn_applied": sum(p["accepted"] for p in proposals),
        "policy_confidence_histogram": histogram,
        "top_reasons": [list(pair) for pair in reasons.most_common(5)],
        "alignment": mean([d.get("confidence", 0) for d in applied] or [0.0])
        - mean([d.get("confidence", 0) for d in rejected] or [0.0]),
    }
    if proposals:
        expected["experimental"] = {"learn_kinds": dict(Counter(p["kind"] for p in proposals))}
    if directions:
        expected["veto_rate"] = sum(
            d.get("status") == "blocked" or d.get("reason") == "veto" for d in directions
        ) / len(directions)
    start = datetime.fromisoformat(prefix[0]["timestamp"])
    for key, rows in (("first_action_ms", acts), ("time_to_veto_ms", enforced)):
        if rows:
            delta = datetime.fromisoformat(rows[0]["timestamp"]) - start
            expected.setdefault("latencies", {})[key] = max(0, ceil(delta.total_seconds() * 1000))
    assert summary["metrics"] == expected


def _checkpoint(events):
    return next(e["payload"] for e in reversed(events) if e.get("event_type") == "run.checkpoint")


def _check(episode, *, terminal=True, process=None, tags=None):
    root = Path(ns.paths(episode)["dir"])
    state = _read(root, "state.json")
    events = list(ns.events.read(episode))
    (observed,) = [e for e in events if e["phase"] == "observe"]
    initial = observed["payload"]["experimental"]["snapshot"]["state"]
    jsonschema.validate(initial, STATE)
    assert initial["episode"] == state["episode"]
    assert initial["process"] == state["process"]
    assert initial["goal"] == state["goal"]
    if terminal:
        summary = _read(root, "summary.json")
        jsonschema.validate(summary, SUMMARY, format_checker=jsonschema.FormatChecker())
        final = _read(root, "final.json")
        files = {file["name"]: file for file in _read(root, "manifest.json")["files"]}
        for name in ("events.jsonl", "state.json", "summary.json", "final.json"):
            assert files[name]["sha256"] == "sha256:" + sha256((root / name).read_bytes()).hexdigest()
        assert final["episode_id"] == summary["episode_id"] == episode
        assert summary["process"]["id"] == final["process_id"]
        assert summary["process"]["run_index"] == final["run_index"]
        assert summary["tags"] == (tags or {})
        _assert_rollups(root, events, summary)
        assert summary["metrics"]["act_count"] == len(state["outcomes"]["actions"])
        assert summary["process"] == (process or state["process"])
        process = summary["process"]
    else:
        for name in ("summary.json", "final.json", "manifest.json"):
            assert not (root / name).exists()
        checkpoint = _checkpoint(events)
        assert checkpoint["status"] == "paused"
        record = _read(root, checkpoint["checkpoint_path"])
        assert record["run_id"] == episode
        assert record["state_hash"] == "sha256:" + sha256((root / "state.json").read_bytes()).hexdigest()
        assert events[record["event_offset"] - 1]["id"] == record["last_event_id"]
        process = process or state["process"]
    _assert_snapshot(state, events, process, tags or {}, "advisory", terminal)
    return state, events


class Graph:
    def invoke(self, payload):
        return "done"


def test_repeated_pause_restores_the_entire_plan(monkeypatch):
    original = MinimalPlanner.build_plan
    calls = []

    def rich(self, **kwargs):
        calls.append(kwargs["goal"])
        steps = original(self, **kwargs)
        steps[1].depends_on = [steps[0].id]
        steps[1].inputs = {"nested": [False, None]}
        steps[1].outputs = {"score": 0}
        steps[1].extensions["x-evidence"] = {"id": "ref"}
        return steps

    monkeypatch.setattr(MinimalPlanner, "build_plan", rich)
    graph = Graph()
    episode = ns.solve("danger", using=graph, intuition=False)
    first, prefix = _check(episode, terminal=False)
    ns.set(intuition_mode="hybrid")
    ns.resume_run(episode, checkpoint_id=_checkpoint(prefix)["checkpoint_id"], using=graph)
    second, middle = _check(episode, terminal=False, process=first["process"])
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=_checkpoint(middle)["checkpoint_id"], using=graph)
    last, events = _check(episode, process=first["process"])
    assert calls == ["danger"]
    (plan_event,) = [e for e in prefix if e["phase"] == "plan"]
    assert first["plan"]["steps"] == plan_event["payload"]["step_records"]
    assert first["plan"]["updated_at"] == plan_event["timestamp"]
    assert first["plan"] == second["plan"] == last["plan"]
    assert events[: len(middle)] == middle
    assert middle[: len(prefix)] == prefix
    assert len(last["outcomes"]["actions"]) == 1


@pytest.mark.parametrize("kind", ["minimal", "graph", "async", "failure", "veto"])
def test_fresh_projection(kind):
    async def success(task):
        return "ok"

    def failure(task):
        raise ValueError("expected")

    if kind == "minimal":
        episode = ns.run("inspect", intuition=False)
    elif kind == "async":
        episode = asyncio.run(ns.solve_async("inspect", using=success, intuition=False))
    elif kind == "veto":
        ns.set(governance_pause_on_veto=False)
        episode = ns.solve("danger", using=Graph(), intuition=False)
    else:
        episode = ns.solve("inspect", using=failure if kind == "failure" else Graph(), intuition=False)
    state, events = _check(episode)
    corrupted = deepcopy(state)
    corrupted["plan"]["steps"][0]["x-unrecorded"] = 1
    with pytest.raises(AssertionError):
        _assert_snapshot(corrupted, events, state["process"], {}, "advisory", True)


@pytest.mark.parametrize("code", [0, 1])
def test_approved_tool_result_has_one_concrete_act(tmp_path, code):
    episode = approvals.prepare_subprocess(
        "Inspect", argv=[sys.executable, "-I", "-c", f"raise SystemExit({code})"], target=tmp_path / "target"
    )
    review = approvals.pending_review(episode)
    approvals.record_decision(
        episode,
        review=review,
        approved=True,
        approver_id="reviewer",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    state, events = _check(episode)
    (action,) = state["outcomes"]["actions"]
    assert action["result_status"] == ("failed" if code else "succeeded")
    (act,) = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    (parent,) = [e for e in events if e["id"] == act["caused_by"]]
    assert parent["phase"] == "governance"
    assert parent["payload"]["decision"] == "allow"
    result = events[events.index(act) - 1]
    assert result["phase"] == "tool"
    assert result["payload"]["draft_id"] == action["x-tool_draft_id"]
    assert result["payload"]["event_name"] == (
        "tool.execution.failed" if code else "tool.execution.succeeded"
    )


@pytest.mark.parametrize("decision", ["REPLAY", "CONFLICT"])
def test_no_concrete_action_for_idempotency_short_circuit(tmp_path, monkeypatch, decision):
    from noesis.domain.tool_contract.enums import IdempotencyDecision
    from noesis.domain.tool_contract.idempotency import IdempotencyEvaluation
    from noesis.infrastructure.tool_invocation.repositories import FileIdempotencyStore

    monkeypatch.setattr(
        FileIdempotencyStore,
        "evaluate",
        lambda self, invocation: IdempotencyEvaluation(IdempotencyDecision[decision], "key", "prior"),
    )
    episode = approvals.prepare_subprocess(
        "Inspect", argv=[sys.executable, "-I", "-c", "pass"], target=tmp_path / "target"
    )
    review = approvals.pending_review(episode)
    approvals.record_decision(
        episode,
        review=review,
        approved=True,
        approver_id="reviewer",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    state, events = _check(episode)
    assert not any(e["payload"].get("event_name") == "tool.execution.started" for e in events)
    assert not state["outcomes"]["actions"]


def test_nested_config_snapshot():
    tags = {"nested": {"observations": [False, None]}, "missing": None}
    captured = deepcopy(tags)

    def mutate(task):
        tags["nested"]["observations"].append("later")
        return "ok"

    episode = ns.solve("inspect", using=mutate, tags=tags, intuition=False)
    _check(episode, tags=captured)


@pytest.mark.parametrize("fail_after_append", [False, True])
def test_action_append_failure_keeps_only_recorded_evidence(monkeypatch, fail_after_append):
    from noesis.runtime.events_emitter import CognitiveEventEmitter

    original = CognitiveEventEmitter.emit

    def emit(self, event, **kwargs):
        if event.payload.get("action_id") == "act-2":
            if fail_after_append:
                original(self, event, **kwargs)
            raise OSError("could not confirm append")
        original(self, event, **kwargs)

    monkeypatch.setattr(CognitiveEventEmitter, "emit", emit)
    episode = ns.run("inspect", intuition=False)
    state, _ = _check(episode)
    assert state["outcomes"]["status"] == "error"
    assert len(state["outcomes"]["actions"]) == 1 + fail_after_append


def test_emitted_schema_and_evidence_negative_controls():
    episode = ns.run("Inspect", intuition=False)
    root = Path(ns.paths(episode)["dir"])
    state, events = _check(episode)
    summary = _read(root, "summary.json")
    assert STATE == _read(ROOT, "docs/schema/state/1.0.0.json")
    for path, value in [
        (("episode", "intuition_mode"), "unrecognized"),
        (("process", "run_index"), False),
        (("outcomes", "actions", 0, "result_status"), "invented"),
        (("outcomes", "actions", 0, "timestamp"), 123),
        (("plan", "steps", 0, "depends_on"), ["one", "one"]),
        (("links", "manifest"), {"href": "manifest.json"}),
        (("memory", "unknown"), "no producer"),
    ]:
        copy = deepcopy(state)
        node = copy
        for part in path[:-1]:
            node = node[part]
        node[path[-1]] = value
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(copy, STATE)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(dict(summary, adapter_result="unverified"), SUMMARY)
    summary["metrics"]["steps"] += 1
    with pytest.raises(AssertionError):
        _assert_rollups(root, events, summary)
    for change in ("timestamp", "extension", "reorder", "metric", "absence", "unknown"):
        copy = deepcopy(state)
        actions = copy["outcomes"]["actions"]
        if change == "timestamp":
            actions[0]["timestamp"] = state["episode"]["started_at"]
        elif change == "extension":
            actions[0]["x-unsupported"] = {"id": 1}
        elif change == "reorder":
            actions.reverse()
        elif change == "metric":
            copy["outcomes"]["metrics"]["added"] = 0
        elif change == "absence":
            del copy["plan"]["rationale"]
        else:
            copy["x-unclassified"] = False
        with pytest.raises(AssertionError):
            _assert_snapshot(copy, events, state["process"], {}, "advisory", True)
