"""Count physical effects independently of the governed action trace."""

import json
from pathlib import Path

import pytest

import noesis as ns
from noesis.runtime.actuation_registry import get_actuation_registry


@pytest.fixture(params=["shell", "adapter"])
def dispatch(request, tmp_path, monkeypatch):
    original = ns.get()
    kind = request.param

    def run(executor, goal="Append one marker"):
        monkeypatch.setattr(get_actuation_registry(), f"{kind}_executor", executor)
        return ns.governed_act(goal=goal, kind=kind, payload={"command": "record"})

    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"), learn_home=str(tmp_path / "learn"),
            planner_mode="minimal", governance_mode="enforce", governance_pause_on_veto=False,
        )
        yield run
    finally:
        ns.set(**original)


def _failed_episode(root: Path, adapter: str):
    events_file, = root.rglob("events.jsonl")
    episode = events_file.parent
    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    summary = json.loads((episode / "summary.json").read_text())
    assert summary["adapter_result"] == adapter
    assert summary["outcome"] == "error"
    assert json.loads((episode / "state.json").read_text())["outcomes"]["status"] == "error"
    assert json.loads((episode / "final.json").read_text())["outcome"] == "error"
    assert (episode / "manifest.json").is_file()
    end, = [e for e in events if e["phase"] == "terminate"]
    assert end["payload"]["status"] == "error"
    return events


def test_body_type_error_after_effect_never_retries(dispatch, tmp_path):
    journal = tmp_path / "effects"
    original = TypeError("executor failed after writing")

    def executor(command):
        with journal.open("a", encoding="utf-8") as stream:
            print(type(command).__name__, file=stream)
        if isinstance(command, str):
            raise original
        return "second dispatch"

    try:
        dispatch(executor)
    except TypeError as exc:
        assert exc is original
    else:
        pytest.fail(f"unexpected success with journal {journal.read_text().splitlines()}")

    assert journal.read_text().splitlines() == ["str"]
    events = _failed_episode(tmp_path, "error")
    candidate, = [e for e in events if e["phase"] == "action_candidate"]
    decision, = [e for e in events if e["phase"] == "governance"]
    assert decision["payload"]["decision"] == "allow"
    act, = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    assert act["payload"]["action_candidate_id"] == candidate["payload"]["action_candidate_id"]
    assert act["caused_by"] == decision["id"]
    assert act["payload"]["result_status"] == act["payload"]["outcome"] == "error"


def test_keyword_only_body_error_is_preserved(dispatch):
    original = TypeError("original cause")

    def executor(*, command):
        raise original

    with pytest.raises(TypeError) as error:
        dispatch(executor)
    assert error.value is original


def test_incompatible_executor_is_rejected_without_act(dispatch, tmp_path):
    def executor(*, unrelated):
        pytest.fail("unexpected dispatch")

    with pytest.raises(TypeError):
        dispatch(executor)
    events = _failed_episode(tmp_path, "skipped")
    assert not any(e["phase"] == "act" for e in events)


def test_governance_precedes_signature_lookup(dispatch):
    class Executor:
        @property
        def __signature__(self):
            pytest.fail("signature lookup before veto")

        def __call__(self, **kwargs):
            pytest.fail("dispatch after veto")

    with pytest.raises(ns.NoesisVeto):
        dispatch(Executor(), goal="Danger operation: delete production database")


def test_positional_mapping_executor(dispatch):
    def executor(payload, /):
        return payload

    assert dispatch(executor) == {"command": "record"}
