"""Replay must inspect each trace before discarding observational IDs."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone
import json

import pytest

from noesis.diagnostics import compare_runs
from noesis.diagnostics.invariants import check_action_candidate_invariants
from noesis.runtime.determinism import DeterministicClock, DeterministicRNG
from noesis.runtime.session import SessionBuilder


def _row(phase, identity, parent=None, **payload):
    row = {"phase": phase, "id": identity, "episode_id": "ep", "payload": payload}
    if parent:
        row["caused_by"] = parent
    if phase.startswith("run."):
        row.update(phase="runtime", event_type=phase)
    return row


def _allow(anchor="plan", suffix=""):
    candidate = _row("action_candidate", "candidate" + suffix, anchor,
                     action_candidate_id="shared", schema_version="action_candidate/1.0.0")
    decision = _row("governance", "decision" + suffix, candidate["id"], decision="allow",
                    mode="enforce", enforced=False, decision_id="same-policy-result",
                    rule_id="rule", policy_id="policy", schema_version="1.1.0")
    act = _row("act", "effect" + suffix, decision["id"], tool="test", action_id="a",
               action_candidate_id="shared", result_status="ok", **{"x-action_candidate_id": "shared"})
    summary = _row("act", "summary" + suffix, anchor, synthetic=True, outcome="ok",
                   input_excerpt="test", adapter="test", reasons=[])
    return [candidate, decision, act, summary]


def _resumed():
    candidate, decision, *_ = _allow()
    decision["payload"].update(decision="veto", enforced=True)
    return [
        _row("plan", "plan"), candidate, decision,
        _row("direction", "block", "decision", status="blocked", reason="governance_veto",
             applied=False, rule_id="rule", policy_id="policy"),
        _row("run.interrupt", "stop", "decision"),
        _row("run.checkpoint", "checkpoint", "stop", checkpoint_id="one", event_offset=5),
        _row("run.resume", "again", "checkpoint", checkpoint_id="one", event_offset=5),
        *_allow("again", "2"),
    ]


def _self_compare(tmp_path, rows):
    for artifact in ("summary", "state", "manifest"):
        (tmp_path / (artifact + ".json")).write_text("{}")
    (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in rows))
    return compare_runs(tmp_path, tmp_path)


def test_scope_is_the_current_attempt_even_when_payload_ids_repeat(tmp_path):
    rows = _resumed()
    rows.insert(-1, dict(rows[-2], id="next", payload={**rows[-2]["payload"], "action_id": "b"}))
    assert not _self_compare(tmp_path, rows).is_drift


@pytest.mark.parametrize("row,parent", [
    (1, "decision"), (2, "plan"), (3, "candidate"), (4, "block"), (5, "decision"),
    (6, "plan"), (7, "plan"), (8, "candidate"), (9, "decision"), (9, "candidate2"),
    (9, "effect2"), (9, "summary2"), (9, None), (9, {}), (9, []), (9, "unknown"),
])
def test_identical_broken_parent_is_drift(tmp_path, row, parent):
    rows = _resumed()
    rows.pop()  # Isolate the concrete chain from summary classification.
    assert not _self_compare(tmp_path, rows).is_drift
    rows[row]["caused_by"] = parent
    assert _self_compare(tmp_path, rows).is_drift


@pytest.mark.parametrize("key", [
    "action_id", "tool", "kind", "step_id", "result_status", "result_artifacts",
    "action_candidate_id", "x-action_candidate_id", "x-direction-handoff", "x-tool_draft_id",
])
def test_synthetic_label_cannot_hide_execution(key):
    rows = [_row("plan", "plan"), *_allow()]
    rows[-1]["payload"][key] = "shared"
    assert check_action_candidate_invariants(rows)


@pytest.mark.parametrize("damage", [
    "missing candidate", "missing id", "empty id", "extension", "duplicate", "episode",
    "unrelated", "wrong decision", "disguised", "nonliteral", "no reasons", "late act",
    "veto then summary", "fail closed", "missing governance", "bad payload", "empty event",
])
def test_allow_trace_cannot_hide_bad_lineage(tmp_path, damage):
    candidate, decision, act, summary = _allow()
    rows = [_row("plan", "plan"), candidate, decision, act, summary]
    if damage not in ("nonliteral", "no reasons", "veto then summary"):
        rows.pop()
    if damage == "missing candidate":
        rows.remove(candidate)
        act["payload"].pop("action_candidate_id")
        act["payload"].pop("x-action_candidate_id")
    elif damage == "missing id":
        act["payload"].pop("action_candidate_id")
    elif damage == "empty id":
        candidate["payload"]["action_candidate_id"] = act["payload"]["action_candidate_id"] = " "
    elif damage == "extension":
        act["payload"]["x-action_candidate_id"] = "other"
    elif damage == "duplicate":
        rows.append(_row("memory", "candidate"))
    elif damage == "episode":
        act["episode_id"] = "other"
    elif damage == "unrelated":
        rows.insert(2, _row("observe", "observed"))
        decision["caused_by"] = "observed"
    elif damage == "wrong decision":
        decision["payload"]["decision"] = "veto"
    elif damage == "disguised":
        act["payload"]["synthetic"] = True
    elif damage == "nonliteral":
        summary["payload"]["synthetic"] = 1
    elif damage == "no reasons":
        summary["payload"].pop("reasons")
    elif damage == "late act":
        rows.insert(3, _row("run.interrupt", "pause", "decision"))
    elif damage == "veto then summary":
        rows.remove(act)
        decision["payload"].update(decision="veto", enforced=True)
    elif damage == "fail closed":
        decision["payload"].update(decision="audit", error={}, failure_policy="fail_closed")
    elif damage == "missing governance":
        rows.remove(decision)
    elif damage == "bad payload":
        act["payload"] = []
    else:
        act["id"] = ""
    assert _self_compare(tmp_path, rows).is_drift


def test_direct_candidate_multiple_acts_and_off():
    candidate, _, act, summary = _allow()
    act["caused_by"] = candidate["id"]
    other = deepcopy(act)
    other["id"] = "other"
    other["payload"]["action_id"] = "b"
    plan = _row("plan", "plan")
    assert not check_action_candidate_invariants([plan, candidate, act, other, summary])
    assert not check_action_candidate_invariants([plan, _row("act", "off", "plan", tool="demo"), summary])


@pytest.mark.parametrize("surface", ["run", "solve", "solve_async"])
@pytest.mark.parametrize("mode,task", [("enforce", "inspect"), ("audit", "Danger")])
def test_fresh_execution_and_self_comparison(tmp_path, surface, mode, task):
    journal = tmp_path / "effects"

    def graph(task):
        with journal.open("a") as out:
            print(task, file=out)
        return "ok"

    roots = []
    for name in ("first", "second"):
        session = SessionBuilder().with_determinism(
            clock=DeterministicClock(start_at=datetime(2025, 1, 1, tzinfo=timezone.utc), tick_ms=5),
            rng=DeterministicRNG(seed=999), episode_timestamp_ms=1735689600000,
        ).build()
        store = tmp_path / name
        session.configure(runs_dir=str(store), planner_mode="meta", learn_mode="off", governance_mode=mode)
        if surface == "run":
            eid = session.run(task, intuition=False)
        elif surface == "solve":
            eid = session.solve(task=task, using=graph, intuition=False)
        else:
            eid = asyncio.run(session.solve_async(task=task, using=graph, intuition=False))
        root = store / ".noesis" / "episodes" / eid
        assert not compare_runs(root, root).is_drift
        roots.append(root)
    assert not compare_runs(*roots).is_drift
    if surface != "run":
        assert journal.read_text().splitlines() == [task, task]


def test_before_dispatch_retry_keeps_checkpoint_but_requires_new_candidate():
    rows = _resumed()
    resume = dict(rows[6], id="retry", caused_by="approved")
    rows[9:] = [_row("tool", "approved", "decision2", event_name="tool.approved"),
                resume, *_allow("retry", "3")]
    assert not check_action_candidate_invariants(rows)
    rows[-2]["caused_by"] = "decision2"
    assert check_action_candidate_invariants(rows)


def test_prepared_candidate_never_replaces_adapter_authority():
    rows = [_row("plan", "plan"), *_allow()]
    rows[3:3] = [
        _row("tool", "auth", "decision", event_name="tool.authz.passed"),
        _row("observe", "observation"),
        _row("action_candidate", "prepared", "auth", kind="tool.local.file_command",
             action_candidate_id="command", schema_version="action_candidate/1.0.0"),
    ]
    assert not check_action_candidate_invariants(rows)
    rows[-2]["payload"].update(action_candidate_id="command", **{"x-action_candidate_id": "command"})
    assert check_action_candidate_invariants(rows)


@pytest.mark.parametrize("damage", [
    "lost candidate", "lost gate", "start after veto", "start after failure", "spent checkpoint",
    "unresolved start", "wrong interrupt", "wrong checkpoint", "offset type", "offset value",
    "governance alias", "second direction", "blocked anchor", "terminal success", "duplicate summary",
])
def test_invalid_attempt_cannot_supply_evidence(tmp_path, damage):
    rows = _resumed()
    if damage in ("lost candidate", "lost gate"):
        rows[9]["payload"].pop("action_candidate_id")
        rows[9]["payload"].pop("x-action_candidate_id")
        rows[9]["caused_by"] = "decision"
        rows[8]["caused_by"] = "again"
        rows[7:8 if damage == "lost candidate" else 9] = []
    elif damage == "start after veto":
        rows.insert(4, _row("tool", "start", "decision", event_name="tool.execution.started"))
    elif damage == "start after failure":
        rows[8]["payload"].update(decision="audit", error={}, failure_policy="fail_closed")
        rows[9:] = [_row("tool", "start", "decision2", event_name="tool.execution.started")]
    elif damage in ("spent checkpoint", "unresolved start"):
        if damage == "unresolved start":
            rows[9:] = [_row("tool", "start", "decision2", event_name="tool.execution.started")]
        rows.extend([dict(rows[6], id="retry", caused_by=rows[-1]["id"]), *_allow("retry", "3")])
    elif damage in ("wrong interrupt", "wrong checkpoint"):
        rows[9:] = [
            _row("run.interrupt", "late", "decision" if damage == "wrong interrupt" else "decision2"),
            _row("run.checkpoint", "next", "stop" if damage == "wrong checkpoint" else "late",
                 checkpoint_id="two", event_offset=10),
        ]
    elif damage == "offset type":
        rows[6]["payload"]["event_offset"] = 5.0
    elif damage == "offset value":
        rows[5]["payload"]["event_offset"] = rows[6]["payload"]["event_offset"] = 4
    elif damage == "governance alias":
        rows[8]["phase"] = "governance.pre_act"
        rows[9]["caused_by"] = "candidate2"
    elif damage == "second direction":
        rows[7]["caused_by"] = "d2"
        rows[7:7] = [_row("direction", "d1", "again"), _row("direction", "d2", "d1")]
    elif damage == "blocked anchor":
        rows[7]["caused_by"] = rows[-1]["caused_by"] = "d"
        rows.insert(7, _row("direction", "d", "again", status="blocked"))
    elif damage == "terminal success":
        rows[4:] = [_row("terminate", "end", status="ok")]
    else:
        rows.append(dict(rows[-1], id="extra"))
    assert _self_compare(tmp_path, rows).is_drift


def test_off_handoff_concrete_act_can_still_reference_the_plan():
    rows = [
        _row("plan", "plan"), _row("direction", "advice", "plan", status="applied"),
        _row("act", "entry", "plan", action_id="a", tool="demo",
             **{"x-direction-handoff": {"plan_event_id": "plan", "direction_event_id": "advice"}}),
        _allow("advice")[-1],
    ]
    assert not check_action_candidate_invariants(rows)


@pytest.mark.parametrize("damage", ["wrong type", "missing policy", "invalid result", "wrong mode"])
def test_policy_error_cannot_disguise_failed_closed_execution(damage):
    rows = [_row("plan", "plan"), *_allow()]
    decision = rows[2]["payload"]
    decision.update(error={"message": "unavailable"}, decision="audit", failure_policy="fail_open")
    assert not check_action_candidate_invariants(rows)
    if damage == "wrong type":
        decision["error"] = False
    elif damage == "missing policy":
        decision.pop("failure_policy")
    elif damage == "invalid result":
        decision["decision"] = "veto"
    else:
        decision["mode"] = "other"
    assert check_action_candidate_invariants(rows)


@pytest.mark.parametrize("damage", ["missing", "redeclared", "none"])
def test_new_pause_requires_its_own_checkpoint(damage):
    rows = _resumed()
    rows[8]["payload"].update(decision="veto", enforced=True)
    rows[9:] = [dict(rows[3], id="block2", caused_by="decision2"),
                dict(rows[4], id="pause2", caused_by="decision2")]
    name = "two" if damage == "none" else "one"
    offset = 5 if damage == "missing" else 11
    parent = "pause2"
    if damage != "missing":
        parent = "checkpoint2"
        rows.append(_row("run.checkpoint", parent, "pause2", checkpoint_id=name, event_offset=offset))
    rows.append(_row("run.resume", "retry", parent, checkpoint_id=name, event_offset=offset))
    rows.extend(_allow("retry", "3"))
    assert bool(check_action_candidate_invariants(rows)) == (damage != "none")
