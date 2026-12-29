"""Synthetic canaries for the public governed executor and its persisted evidence."""

import hashlib
import json

import pytest

import noesis as ns
from noesis.domain.faculties.governance import PreActGovernor
from noesis.runtime.actuation_registry import get_actuation_registry
from noesis.runtime.artifacts.ids import action_candidate_uuid


MARKER = "SYNTHETIC_PUBLIC_SENTINEL_037"


def digest(value):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(data.encode()).hexdigest()


@pytest.fixture(params=["shell", "adapter"])
def run(request, tmp_path, monkeypatch):
    original = ns.get()
    kind = request.param

    def dispatch(executor, payload, *, goal="record mock", redaction=None, **options):
        monkeypatch.setattr(get_actuation_registry(), f"{kind}_executor", executor)
        return ns.governed_act(goal=goal, kind=kind, payload=payload, redaction=redaction, **options)

    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"), learn_home=str(tmp_path / "learn"),
            planner_mode="minimal", governance_mode="enforce", governance_pause_on_veto=False,
            governance_failure_policy="fail_closed",
        )
        yield dispatch
    finally:
        ns.set(**original)


def evidence(root, *, protected=True):
    trace, = root.rglob("events.jsonl")
    if protected:
        leaks = [p.relative_to(root) for p in root.rglob("*") if p.is_file()
                 and p.name != "journal" and MARKER.encode() in p.read_bytes()]
        assert not leaks
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    return trace.parent, events


def one(events, phase):
    event, = [e for e in events if e["phase"] == phase and not e["payload"].get("synthetic")]
    return event["payload"]


def test_default_env_protects_evidence_only(run, tmp_path, monkeypatch):
    env = {"MODE": MARKER, "LANG": "français"}
    payload = {"command": "echo marker", "env": env}
    authorized = []
    journal = tmp_path / "journal"

    def evaluate(self, *, goal, plan, action):
        authorized.append(action)
        return self.evaluate(goal=goal, plan=plan)

    def execute(*, command, env):
        with journal.open("a") as f:
            print(json.dumps([command, env]), file=f)
        return "done"

    monkeypatch.setattr(PreActGovernor, "evaluate_action", evaluate, raising=False)
    assert run(execute, payload) == "done"
    assert [json.loads(line) for line in journal.read_text().splitlines()] == [["echo marker", env]]
    action, = authorized
    assert action.payload == payload and action.redaction.field_rules == {}
    ep, events = evidence(tmp_path)
    candidate = one(events, "action_candidate")
    assert candidate["payload"] == {"command": "echo marker", "env": digest(env)}
    assert candidate["redaction"]["field_rules"] == {"command": "plaintext", "env": "hash"}
    assert candidate["redaction"]["mode"] == "hash_only"
    assert candidate["action_candidate_id"] == action.id == str(action_candidate_uuid(ep.name, action.canonical_json()))
    act = one(events, "act")
    assert act["action_candidate_id"] == action.id
    assert act["input_excerpt"] == "echo marker"
    assert (ep / "manifest.json").exists()


@pytest.mark.parametrize("field", ["command", "cmd", "input_excerpt", "tool", "adapter_label"])
def test_explicit_field_rule_covers_excerpts_labels_and_result(run, tmp_path, field):
    payload = {field: MARKER, "other": "visible"}
    spec = {"mode": "redacted", "policy_id": "test", "policy_version": "1", "field_rules": {field: "redact"}}
    received = run(lambda data, /: data, payload, redaction=spec)
    assert received == payload and received[field] == MARKER
    _, events = evidence(tmp_path)
    candidate = one(events, "action_candidate")
    assert candidate["payload"] == {field: "[REDACTED]", "other": "visible"}
    assert candidate["redaction"]["policy_id"] == "test"
    if field in ("command", "cmd", "input_excerpt"):
        assert one(events, "act")["input_excerpt"] == "[REDACTED]"


def test_explicit_hash_applies_before_excerpt_truncation(run, tmp_path):
    command = MARKER + "x" * 160
    spec = {"field_rules": {"command": "hash"}}
    assert run(lambda command: command, {"command": command}, redaction=spec) == command
    _, events = evidence(tmp_path)
    assert one(events, "action_candidate")["payload"]["command"] == digest(command)
    assert one(events, "act")["input_excerpt"] == digest(command)


@pytest.mark.parametrize("mode", ["audit", "enforce", "off"])
def test_executor_error_echo_never_reenters_evidence(run, tmp_path, mode):
    ns.set(governance_mode=mode)
    original = TypeError("echo " + MARKER)
    journal = tmp_path / "journal"

    def fail(env):
        with journal.open("a") as f:
            print(env["MODE"], file=f)
        raise original

    with pytest.raises(TypeError) as err:
        run(fail, {"env": {"MODE": MARKER}})
    assert err.value is original and journal.read_text().splitlines() == [MARKER]
    ep, events = evidence(tmp_path)
    assert one(events, "act")["result_status"] == "error"
    assert json.loads((ep / "final.json").read_text())["outcome"] == "error"


@pytest.mark.parametrize("pause", [False, True])
def test_veto_preserves_authority_without_exposing_input(run, tmp_path, pause):
    ns.set(governance_pause_on_veto=pause)
    with pytest.raises(ns.NoesisVeto) as err:
        run(lambda **_: pytest.fail("dispatch"), {"env": {"A": MARKER}}, goal="danger")
    ep, events = evidence(tmp_path)
    assert err.value.action_candidate_id == one(events, "action_candidate")["action_candidate_id"]
    assert not any(e["phase"] == "act" for e in events)
    assert (ep / "manifest.json").exists() != pause
    assert (ep / "final.json").exists() != pause


def test_policy_failure_echo_is_protected(run, tmp_path, monkeypatch):
    def fail(self, *, goal, plan, action):
        raise RuntimeError(action.payload["env"]["A"])

    monkeypatch.setattr(PreActGovernor, "evaluate_action", fail, raising=False)
    with pytest.raises(RuntimeError):
        run(lambda **_: pytest.fail("dispatch"), {"env": {"A": MARKER}})
    _, events = evidence(tmp_path)
    from noesis.domain.faculties.governance import GovernanceDecision, GovernanceResult

    original = GovernanceResult(
        decision=GovernanceDecision.AUDIT, score=0.0, rule_id="rule:governance.failure",
        policy_id="policy:runtime.governance", policy_version="1.0.0",
        message="Governance evaluation failed", details={"error": {"type": "RuntimeError", "message": MARKER}},
    )
    decision = one(events, "governance")
    assert decision["error"]["type"] == "RuntimeError"
    assert decision["governance_id"] == str(original.governance_id)
    assert not any(e["phase"] == "act" for e in events)


def test_full_is_an_explicit_override(run, tmp_path):
    payload = {"env": {"A": MARKER}}
    assert run(lambda **kw: kw, payload, redaction={"mode": "full"}) == payload
    _, events = evidence(tmp_path, protected=False)
    assert one(events, "action_candidate")["payload"] == payload


def test_protected_copy_in_command_and_nested_environment(run, tmp_path):
    payload = {"command": "run " + MARKER, "args": [{"environment": {"MODE": MARKER}}]}
    assert run(lambda **kw: kw, payload) == payload
    _, events = evidence(tmp_path)
    assert one(events, "act")["input_excerpt"] == digest(payload["command"])


@pytest.mark.parametrize("env", [{"MODE": MARKER}, ["MODE=" + MARKER], "MODE=" + MARKER])
def test_environment_echoes_in_values_and_mapping_keys(run, tmp_path, env):
    payload = {"env": env, "command": "run " + MARKER, "args": {MARKER: "ordinary"}, MARKER: "field"}
    assert run(lambda **kw: kw, payload) == payload
    _, events = evidence(tmp_path)
    assert one(events, "act")["input_excerpt"] == digest(payload["command"])
    candidate = one(events, "action_candidate")
    assert candidate["payload"]["args"] == digest(payload["args"])
    assert len(candidate["payload"]) == len(payload)


def test_numeric_value_repeated_in_command(run, tmp_path):
    payload = {"env": {"MODE": 56789109901}, "command": "echo 56789109901"}
    assert run(lambda **kw: kw, payload) == payload
    _, events = evidence(tmp_path)
    assert one(events, "act")["input_excerpt"] == digest(payload["command"])


def test_governance_and_candidate_metadata_keep_ids_without_echoes(run, tmp_path, monkeypatch):
    from dataclasses import replace

    decisions = []

    def evaluate(self, *, goal, plan, action):
        assert action.provenance["adapter"] == MARKER and MARKER in action.risk_tags
        result = replace(self.evaluate(goal=goal, plan=plan), details={MARKER: "value"},
                         message="echo " + MARKER, governance_id=None)
        decisions.append(result)
        return result

    monkeypatch.setattr(PreActGovernor, "evaluate_action", evaluate, raising=False)
    assert run(lambda **_: "ok", {"env": {"MODE": MARKER}},
               provenance={"adapter": MARKER}, risk_tags=[MARKER, "ordinary"]) == "ok"
    _, events = evidence(tmp_path)
    assert one(events, "governance")["governance_id"] == str(decisions[0].governance_id)
    candidate = one(events, "action_candidate")
    assert "ordinary" in candidate["risk_tags"]
    assert "plan_step_id" in candidate["provenance"]


def test_policy_cannot_change_the_approved_inputs_or_evidence(run, tmp_path, monkeypatch):
    payload = {"args": {"note": "original"}, "env": {"MODE": MARKER}}

    def evaluate(self, *, goal, plan, action):
        action.payload["args"]["note"] = action.payload["env"]["MODE"]
        return self.evaluate(goal=goal, plan=plan)

    monkeypatch.setattr(PreActGovernor, "evaluate_action", evaluate, raising=False)
    assert run(lambda **kw: kw["args"]["note"], payload) == "original"
    assert payload["args"]["note"] == "original"
    _, events = evidence(tmp_path)
    assert one(events, "action_candidate")["payload"]["args"] == {"note": "original"}


def test_action_policy_may_echo_part_of_a_protected_field(run, tmp_path, monkeypatch):
    from dataclasses import replace

    def evaluate(self, *, goal, plan, action):
        value = action.payload["command"].split()[-1]
        return replace(self.evaluate(goal=goal, plan=plan), message=value, details={"copy": value})

    monkeypatch.setattr(PreActGovernor, "evaluate_action", evaluate, raising=False)
    run(lambda **_: "ok", {"command": "mock --value " + MARKER}, redaction={"field_rules": {"command": "hash"}})
    _, events = evidence(tmp_path)
    assert one(events, "governance")["decision"] == "allow"


def test_nested_environment_does_not_classify_ordinary_siblings_as_secrets(run, tmp_path):
    payload = {"command": "show tasks", "args": {"env": {"A": MARKER}, "subcmd": "show"}}
    run(lambda **_: "ok", payload)
    _, events = evidence(tmp_path)
    assert one(events, "action_candidate")["payload"]["command"] == "show tasks"


def test_invalid_rule_fails_before_persistence_or_dispatch(run, tmp_path):
    with pytest.raises(ValueError, match="redaction"):
        run(lambda **_: pytest.fail("dispatch"), {"env": {"A": MARKER}}, redaction={"field_rules": {"env": "typo"}})
    assert not list(tmp_path.rglob("events.jsonl"))


def test_container_attributes_cannot_bypass_policy(run, tmp_path, monkeypatch):
    from threading import RLock

    class Environment(dict):
        pass

    env = Environment(MODE=MARKER)
    env.lock = RLock()
    calls = []

    def evaluate(self, *, goal, plan, action):
        calls.append(action.payload["env"])
        return self.evaluate(goal="danger", plan=plan)

    ns.set(governance_failure_policy="fail_open")
    monkeypatch.setattr(PreActGovernor, "evaluate_action", evaluate, raising=False)
    with pytest.raises(ns.NoesisVeto):
        run(lambda **_: pytest.fail("policy bypass"), {"env": env})
    assert calls == [env]
    _, events = evidence(tmp_path)
    assert one(events, "governance")["decision"] == "veto"
    assert not any(e["phase"] == "act" for e in events)


@pytest.mark.parametrize("value", ["3", "e"])
def test_short_environment_value_preserves_plan_lineage(run, tmp_path, value):
    run(lambda **_: "ok", {"env": {"A": value}})
    _, events = evidence(tmp_path)
    candidate = one(events, "action_candidate")
    assert candidate["provenance"]["plan_step_id"] == one(events, "act")["step_id"]
    assert candidate["provenance"]["plan_step_kind"] == "verify"
    assert candidate["payload"]["env"] == digest({"A": value})
