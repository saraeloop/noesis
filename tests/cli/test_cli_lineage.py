"""Requested semantic checks share replay's raw, attempt-local lineage."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path

import pytest

import noesis as ns
from noesis.cli.terminal import read_terminal, validate_payloads
from noesis.diagnostics.invariants import check_action_candidate_invariants
from noesis.trace.events import read_events


@pytest.fixture(scope="module")
def resumed_trace(tmp_path_factory):
    store = tmp_path_factory.mktemp("lineage")
    session = ns.create_session()
    session.configure(
        runs_dir=str(store), learn_home=str(store / "learn"), learn_mode="off",
        governance_mode="enforce", governance_pause_on_veto=True, planner_mode="minimal",
    )
    calls = []

    def graph(task):
        calls.append(task)
        return "confirmed"

    with ns.session_provider().use(session):
        episode = ns.solve(task="Danger", using=graph, intuition=False)
        root = Path(ns.paths(episode)["dir"])
        for mode in ("enforce", "audit"):
            events = read_events(root)
            assert not calls and not read_terminal({}, events, validate=True)[1]
            checkpoint = next(e for e in reversed(events) if e.get("event_type") == "run.checkpoint")
            session.configure(governance_mode=mode)
            ns.resume_run(episode, checkpoint_id=checkpoint["payload"]["checkpoint_id"], using=graph)
    assert calls == ["Danger"]
    return json.loads((root / "summary.json").read_bytes()), read_events(root)


def _issues(summary, events):
    issues = validate_payloads(summary, events, validate=True, schema_override=None)
    assert read_terminal(summary, events, validate=True)[1] == issues
    return issues


@pytest.mark.parametrize("damage", [
    "candidate", "decision", "extension", "parent", "concrete", "interrupt",
    "primary", "both", "anchor", "block", "prior interrupt", "aggregate",
])
def test_requested_lineage_checks(resumed_trace, damage):
    summary, original = resumed_trace
    events = deepcopy(original)
    assert not _issues(summary, events)

    def rows(phase):
        return [e for e in events if (e.get("event_type") or e["phase"]) == phase]

    _, previous, candidate = rows("action_candidate")
    first, prior, decision = rows("governance")
    act, aggregate = rows("act")
    assert previous["payload"]["action_candidate_id"] == candidate["payload"]["action_candidate_id"]
    if damage == "candidate":
        decision["caused_by"] = previous["id"]
    elif damage == "decision":
        act["caused_by"] = prior["id"]
    elif damage == "extension":
        act["payload"]["x-action_candidate_id"] = "other"
    elif damage == "parent":
        del act["caused_by"]
    elif damage == "concrete":
        act["payload"]["synthetic"] = True
    elif damage == "interrupt":
        rows("run.interrupt")[0]["caused_by"] = rows("direction")[0]["id"]
    elif damage in ("primary", "both"):
        if damage == "both":
            del act["payload"]["x-action_candidate_id"]
            assert not _issues(summary, events)
        del act["payload"]["action_candidate_id"]
    elif damage == "anchor":
        candidate["caused_by"] = rows("run.resume")[0]["id"]
    elif damage == "block":
        rows("direction")[0]["caused_by"] = rows("action_candidate")[0]["id"]
    elif damage == "prior interrupt":
        rows("run.interrupt")[1]["caused_by"] = first["id"]
    else:
        aggregate["caused_by"] = prior["id"]

    assert read_terminal(summary, events) == read_terminal(summary, original)
    assert not validate_payloads(summary, events, validate=False, schema_override=None)
    violations = check_action_candidate_invariants(events)
    issues = _issues(summary, events)
    assert violations and len(violations) == len(issues)
    for issue, violation in zip(issues, violations):
        assert issue.startswith("events.jsonl:") and issue.endswith(violation.detail)


def test_terminal_demo_exception_is_reader_only(demo_run):
    summary = json.loads((demo_run / "summary.json").read_bytes())
    events = read_events(demo_run)
    assert check_action_candidate_invariants(events)
    assert not _issues(summary, events)
    block = next(e for e in events if e["phase"] == "direction")
    block["payload"]["policy_id"] = "other"
    assert read_terminal(summary, events) == ("vetoed", [])
    assert _issues(summary, events)


def test_compatibility_ends_at_resume(resumed_trace):
    summary, original = resumed_trace
    events = deepcopy(original)
    # Exercise the blocked-first order on the first pause only. Keep every
    # recorded event, including the later pause and actual audit execution.
    index = next(i for i, e in enumerate(events) if e["phase"] == "action_candidate")
    candidate, decision, block, interrupt, checkpoint = events[index:index + 5]
    block["caused_by"] = candidate["caused_by"]
    candidate["caused_by"] = decision["caused_by"] = block["id"]
    events[index:index + 3] = block, candidate, decision
    assert not _issues(summary, events)
    assert check_action_candidate_invariants(events)

    for target, key, value in (
        (interrupt, "status", "complete"), (interrupt, "kind", "run.resume"),
        (checkpoint, "status", "done"), (checkpoint, "kind", "run.terminate"),
        (block, "event_name", "tool.execution.started"),
        (block, "event_name", "tool.execution.succeeded"),
        (block, "event_name", "tool.replayed"),
    ):
        damaged = deepcopy(events)
        damaged[events.index(target)]["payload"][key] = value
        assert _issues(summary, damaged), (key, value)

    del candidate["caused_by"]
    assert _issues(summary, events)  # Parentless only in the terminal demo topology.
    candidate["caused_by"] = block["id"]
    for i, row in enumerate(events):
        if i > index + 4 and row["phase"] in ("action_candidate", "governance", "direction", "act"):
            damaged = deepcopy(events)
            damaged[i]["caused_by"] = decision["id"]
            assert _issues(summary, damaged), i


def test_existing_diagnostics_take_precedence(resumed_trace):
    summary, original = resumed_trace
    events = deepcopy(original)
    decisions = [e for e in events if e["phase"] == "governance"]
    line = events.index(decisions[-1]) + 1
    decisions[-1]["id"] = decisions[0]["id"]
    assert _issues(summary, events) == [
        f"events.jsonl: line {line} missing or duplicate event identity",
        f"events.jsonl: line {line + 1} missing preceding causal parent",
    ]
    decisions[-1]["caused_by"] = {}
    issues = _issues(summary, events)
    assert len(issues) == 1 and "schema:events/" in issues[0]


def test_replay_field_checks_stay_separate(resumed_trace):
    summary, original = resumed_trace
    events = deepcopy(original)
    candidate = next(e for e in events if e["phase"] == "action_candidate")
    candidate["payload"]["state_hash"] = "invalid"
    assert [v.detail for v in check_action_candidate_invariants(events)] == ["action_candidate state_hash invalid"]
    assert not _issues(summary, events)
