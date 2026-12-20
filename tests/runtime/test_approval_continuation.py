"""Fault injection behind the installed-package public approval contract."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys

import pytest

import noesis as ns
from noesis import approvals
from noesis.domain.tool_contract import fingerprint_payload
from noesis.infrastructure.tool_invocation.file_command import FileCommandPreflight


@pytest.fixture
def command(tmp_path):
    original = ns.get()
    try:
        ns.set(runs_dir=str(tmp_path / "runs"), planner_mode="minimal", governance_mode="enforce")
        target = tmp_path / "effect"
        episode = approvals.prepare_subprocess(
            "Apply record",
            target=target,
            argv=[
                sys.executable,
                "-c",
                "import sys; open(sys.argv[1],'a').write('start'); open(sys.argv[3],'a').write(sys.argv[2])",
                str(tmp_path / "journal"),
                "ok",
            ],
        )
        review = approvals.pending_review(episode)
        _approve(episode, review)
        yield episode, review, target, Path(ns.paths(episode)["dir"])
    finally:
        ns.set(**original)


def _approve(episode, review):
    approvals.record_decision(
        episode,
        review=review,
        approved=True,
        approver_id="external",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
    )


@pytest.mark.parametrize(
    "change", ["argument", "target", "permission", "context", "missing", "other_episode"]
)
def test_stored_approval_cannot_be_repurposed(command, change):
    episode, review, target, root = command
    (draft,) = (root / "tool_invocations/prepared").glob("*.json")
    original = draft.read_bytes()
    data = json.loads(original)
    other = target.with_name("other")
    if change in ("argument", "target"):
        payload = data["payload"]["normalized_payload"]
        payload["argv"][-2 if change == "argument" else -1] = (
            "changed" if change == "argument" else str(other)
        )
        data["payload"]["request_fingerprint"] = fingerprint_payload(payload)
    elif change == "permission":
        data["governance"]["requires_approval"] = False
    elif change == "context":
        data["security"]["principal_id"] = "different"
    elif change == "other_episode":
        (path,) = (root / "tool_invocations/approvals").glob("*.json")
        decision = json.loads(path.read_text())
        decision["run_id"] = "ep_other"
        path.write_text(json.dumps(decision))
    if change == "missing":
        draft.unlink()
    else:
        draft.write_text(json.dumps(data))
    before = (root / "events.jsonl").read_bytes()
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert (root / "events.jsonl").read_bytes() == before
    assert not target.exists() and not other.exists()
    draft.write_bytes(original)
    _approve(episode, review)
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert target.read_text() == "ok"


def test_material_change_after_resume_repauses_before_dispatch(command, monkeypatch):
    episode, review, target, root = command
    compute = FileCommandPreflight.compute

    def change_after_resume(self, *, invocation):
        if '"run.resume"' in (root / "events.jsonl").read_text():
            target.write_text("changed")
        return compute(self, invocation=invocation)

    with monkeypatch.context() as patch:
        patch.setattr(FileCommandPreflight, "compute", change_after_resume)
        ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert target.read_text() == "changed"
    assert "tool.execution.started" not in (root / "events.jsonl").read_text()
    assert not (root / "final.json").exists()
    again = approvals.pending_review(episode)
    assert again["checkpoint_id"] != review["checkpoint_id"]
    assert again["invocation"] == review["invocation"]
    target.unlink()
    _approve(episode, again)
    ns.resume_run(episode, checkpoint_id=again["checkpoint_id"])
    assert target.read_text() == "ok"
    assert (root / "final.json").exists()


def test_continuation_does_not_call_planner_or_preparer(command, monkeypatch):
    episode, review, target, root = command

    def unexpected(*args, **kwargs):
        pytest.fail("continuation attempted to plan or prepare")

    monkeypatch.setattr("noesis.domain.planner.minimal.MinimalPlanner.build_plan", unexpected)
    monkeypatch.setattr("noesis.usecases.tool_invocation.runtime_bridge.prepare_tool_invocation", unexpected)
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert target.read_text() == "ok"


def test_governance_veto_has_no_approvable_command(command):
    _, _, target, _ = command
    ns.set(governance_pause_on_veto=True)
    blocked = approvals.prepare_subprocess(
        "Danger operation",
        argv=[sys.executable, "-c", "raise AssertionError"],
        target=target,
    )
    root = Path(ns.paths(blocked)["dir"])
    assert "run.checkpoint" in (root / "events.jsonl").read_text()
    assert "tool.approval.pending" not in (root / "events.jsonl").read_text()
    with pytest.raises(approvals.ApprovalDecisionBindingError):
        approvals.pending_review(blocked)


def test_revocation_during_dispatch_preflight_is_honored(command, monkeypatch):
    episode, review, target, root = command
    (decision_path,) = (root / "tool_invocations/approvals").glob("*.json")
    compute = FileCommandPreflight.compute

    def revoke_during_preflight(self, *, invocation):
        if '"run.resume"' in (root / "events.jsonl").read_text():
            current = json.loads(decision_path.read_text())
            current["status"] = "rejected"
            decision_path.write_text(json.dumps(current))
        return compute(self, invocation=invocation)

    monkeypatch.setattr(FileCommandPreflight, "compute", revoke_during_preflight)
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert not target.exists()
    assert "tool.execution.started" not in (root / "events.jsonl").read_text()
    assert approvals.pending_review(episode)["invocation"] == review["invocation"]


@pytest.mark.parametrize("change", ["expiry", "revoke", "target"])
def test_authority_after_blocking_start_record(command, monkeypatch, change):
    from noesis.usecases.tool_invocation import review as guard
    from noesis.usecases.tool_invocation.runtime_bridge import RuntimeToolEventRecorder

    episode, review, target, root = command
    record = RuntimeToolEventRecorder.record
    (path,) = (root / "tool_invocations/approvals").glob("*.json")
    decision = json.loads(path.read_text())

    class DelayedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(decision["expires_at"]).astimezone(tz)

    def delay(self, **kwargs):
        record(self, **kwargs)
        if kwargs["event_name"] == "tool.execution.started":
            if change == "expiry":
                patch.setattr(guard, "datetime", DelayedClock)
            elif change == "revoke":
                path.write_text(json.dumps({**decision, "status": "rejected"}))
            else:
                target.write_text("changed")

    with monkeypatch.context() as patch:
        patch.setattr(RuntimeToolEventRecorder, "record", delay)
        ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert not target.with_name("journal").exists()
    assert (target.read_text() if target.exists() else "") == ("changed" if change == "target" else "")
    events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
    tools = [e for e in events if e["phase"] == "tool"]
    start, denial = tools[-2:]
    assert start["payload"]["stage"] == "pre_dispatch"
    assert denial["payload"]["event_name"] == "tool.authz.denied"
    assert denial["payload"]["dispatched"] is False
    assert denial["caused_by"] == start["id"]
    assert not (root / "final.json").exists()
    again = approvals.pending_review(episode)
    assert again["invocation"] == review["invocation"]
    target.unlink(missing_ok=True)
    _approve(episode, again)
    ns.resume_run(episode, checkpoint_id=again["checkpoint_id"])
    assert target.read_text() == "ok"
    assert target.with_name("journal").read_text() == "start"


@pytest.mark.parametrize("key,value", [("decision_id", None), ("approver_id", " "), ("approver_id", 3)])
def test_invalid_decision_identity(command, key, value):
    episode, review, target, root = command
    (path,) = (root / "tool_invocations/approvals").glob("*.json")
    path.write_text(json.dumps({**json.loads(path.read_text()), key: value}))
    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    assert not target.exists()
    assert approvals.pending_review(episode) == review
