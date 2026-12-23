"""Recovery qualification, separate from live overlap. Only disposable workers exit."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import noesis as ns
import pytest
from noesis.domain.run_lifecycle import RunLifecycleError, RunSealedError

from test_resume_admission import Command, decide, snapshot, wait_until

pytest_plugins = ["test_resume_admission"]

# Exit at a method boundary in this worker only. All evidence and execution
# through the selected boundary come from the actual runtime.
STOP = """
import os, sys
from pathlib import Path
import noesis as ns
from noesis import core
from noesis.usecases.tool_invocation.runtime_bridge import RuntimeToolEventRecorder

_, store, episode, checkpoint, where, target = sys.argv
ns.set(runs_dir=store, planner_mode="minimal", governance_mode="enforce",
       governance_failure_policy="fail_closed")
original = RuntimeToolEventRecorder.record
def record(self, **kwargs):
    name = kwargs["event_name"]
    if name == "tool.execution.started" and where == "before":
        os._exit(77)
    if name == "tool.execution.succeeded" and where == "effect":
        os._exit(77)
    original(self, **kwargs)
    if where == "denied":
        if name == "tool.execution.started":
            Path(target).write_text("changed")
        elif name == "tool.authz.denied":
            os._exit(77)
    if ((name == "tool.execution.started" and where == "intent")
        or (name == "tool.execution.succeeded" and where == "receipt")
        or (name == "tool.execution.failed" and where == "timeout")):
        os._exit(77)
RuntimeToolEventRecorder.record = record
if where == "final":
    core._finalize_manifest = lambda ctx: os._exit(77)
ns.resume_run(episode, checkpoint_id=checkpoint)
"""


def stop_at(action, where):
    if where != "timeout":
        action.release()
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            STOP,
            str(action.runs),
            action.episode,
            action.checkpoint,
            where,
            str(action.target),
        ],
        timeout=15,
        check=False,
    )
    assert result.returncode == 77
    trace = (action.root / "events.jsonl").read_bytes()
    assert trace.startswith(action.prefix)
    events = [json.loads(line) for line in trace.splitlines()]
    assert sum(e.get("event_type") == "run.resume" for e in events) == 1
    names = [e["payload"].get("event_name") for e in events]
    assert names.count("tool.execution.started") == (where != "before")
    assert names.count("tool.execution.succeeded") == (where in {"receipt", "final"})
    assert names.count("tool.execution.failed") == (where == "timeout")
    assert (action.root / "final.json").exists() == (where == "final")
    assert not (action.root / "manifest.json").exists()
    return events


def refuse(action):
    before = snapshot(action.root)
    entries, effects = action.entries(), action.effects()
    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        action.resume()
    assert snapshot(action.root) == before
    assert action.entries() == entries
    assert action.effects() == effects


def test_before_start_explicit_retry(command):
    stop_at(command, "before")
    assert not command.entries() and not command.effects()
    before = (command.root / "events.jsonl").read_bytes()
    assert command.resume() == command.episode
    assert len(command.entries()) == 1 and command.effects() == list(command.entries())
    trace = (command.root / "events.jsonl").read_bytes()
    assert trace.startswith(before)
    assert sum(json.loads(line)["phase"] == "plan" for line in trace.splitlines()) == 1
    assert (
        json.loads((command.root / "final.json").read_bytes())["outcome"] == "success"
    )


def test_start_before_handoff(command):
    stop_at(command, "intent")
    assert not command.entries() and not command.effects()
    refuse(command)


@pytest.mark.parametrize("where", ["effect", "receipt"])
@pytest.mark.parametrize("restore", [False, True])
def test_completed_child_before_seal(command, where, restore):
    stop_at(command, where)
    assert len(command.entries()) == 1 and command.effects() == list(command.entries())
    if restore:
        # Keep the physical journal, simulating a destination back at baseline.
        command.target.rename(command.directory / "first-effect")
    refuse(command)


def test_final_before_manifest(command):
    stop_at(command, "final")
    sealed = snapshot(command.root)
    with pytest.raises(RunSealedError):
        command.resume()
    assert snapshot(command.root) == sealed
    assert len(command.entries()) == 1 and command.effects() == list(command.entries())


def test_timeout_receipt_is_not_a_retry_license(command, tmp_path):
    action = Command(tmp_path / "timeout", command.runs, timeout_ms=1200)
    events = stop_at(action, "timeout")
    assert len(action.entries()) == 1 and not action.effects()
    assert "timeout" in events[-1]["payload"]["reason_code"].lower()
    action.release()
    refuse(action)


def test_live_child_after_worker_death(command):
    with command.worker() as owner:
        wait_until(command.entries)
        (pid,) = command.entries()
        assert not command.effects()
        owner.kill()
        assert owner.wait(timeout=5) != 0
        before = snapshot(command.root)
        assert b"tool.execution.started" in before[Path("events.jsonl")]
        with ThreadPoolExecutor(max_workers=1) as pool:
            retry = pool.submit(command.resume)
            try:
                wait_until(lambda: retry.done() or len(command.entries()) > 1)
            finally:
                command.release()
                wait_until(lambda: (command.directory / f"done.{pid}").exists())
            with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
                retry.result(timeout=10)
        assert command.effects() == [pid] and command.entries() == {pid}
        assert snapshot(command.root) == before


@pytest.mark.parametrize("operation", ["checkpoint", "resume", "interrupt", "grant"])
def test_no_replacement_authority_after_start(command, operation):
    stop_at(command, "intent")
    before = snapshot(command.root)
    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        if operation == "grant":
            decide(command.episode, command.review)
        elif operation == "resume":
            ns.resume(command.episode, checkpoint_id=command.checkpoint)
        else:
            getattr(ns, operation)(command.episode)
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


def test_before_start_still_requires_current_authority(command):
    stop_at(command, "before")
    decide(command.episode, command.review, approved=False)
    before = snapshot(command.root)
    assert command.resume() == command.episode
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()
    decide(command.episode, command.review)
    assert command.resume() == command.episode
    assert len(command.entries()) == 1 and command.effects() == list(command.entries())


def test_denial_without_repause_is_not_a_retry_license(command):
    events = stop_at(command, "denied")
    start, denial = events[-2:]
    assert start["payload"]["event_name"] == "tool.execution.started"
    assert denial["payload"]["event_name"] == "tool.authz.denied"
    assert denial["payload"]["dispatched"] is False
    assert denial["caused_by"] == start["id"]
    assert not command.entries() and command.target.read_text() == "changed"
    command.target.unlink()
    refuse(command)


def test_torn_attempt_evidence_is_preserved(command):
    from noesis.trace.events import EventLogIntegrityError

    stop_at(command, "intent")
    with (command.root / "events.jsonl").open("ab") as trace:
        trace.write(b'{"id":')
    before = snapshot(command.root)
    with pytest.raises(EventLogIntegrityError):
        command.resume()
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


@pytest.mark.parametrize("route", ["session", "context", "revoke"])
def test_abandoned_start_across_entry_points(command, route):
    stop_at(command, "intent")
    other = ns.create_session()
    other.configure(
        runs_dir=str(command.root.parent),
        planner_mode="minimal",
        governance_mode="enforce",
        governance_failure_policy="fail_closed",
    )
    before = snapshot(command.root)
    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        if route == "revoke":
            with ns.session_provider().use(other):
                decide(command.episode, command.review, approved=False)
        elif route == "session":
            other.resume_run(command.episode, checkpoint_id=command.checkpoint)
        else:
            ns.resume_run(
                command.episode, checkpoint_id=command.checkpoint, context=other.context
            )
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


def repause(command, monkeypatch, fault=None):
    from uuid import uuid4

    from noesis import approvals
    from noesis.usecases.tool_invocation import runtime_bridge

    write = runtime_bridge.write_event
    injected = []

    def intercept(directory, event):
        # Induce a real last-moment preflight denial. For negative controls
        # perturb one record before the runtime hashes the new checkpoint.
        payload = event["payload"]
        name = payload["event_name"]
        if name == "tool.approved" and fault == "missing_approval_parent":
            event["caused_by"] = str(uuid4())
        if name == "tool.execution.started":
            if fault == "earlier_unresolved_start":
                write(directory, {**event, "id": str(uuid4())})
            elif fault == "dispatch_on_start":
                payload["dispatched"] = True
            elif fault == "wrong_decision":
                payload["decision_id"] = str(uuid4())
            elif fault == "wrong_review":
                payload["review_fingerprint"] = "sha256:" + "0" * 64
            elif fault == "wrong_candidate":
                payload["candidate_id"] = str(uuid4())
            write(directory, event)
            command.target.write_text("changed")
            return
        if name == "tool.authz.denied":
            assert payload["dispatched"] is False
            if fault == "false_as_integer":
                payload["dispatched"] = 0
            elif fault == "conflicting_denial":
                payload["decision_id"] = str(uuid4())
            elif fault == "wrong_parent":
                event["caused_by"] = str(uuid4())
            elif fault == "wrong_request":
                payload["request_id"] = "other-request"
            elif fault == "wrong_draft":
                payload["draft_id"] = "other-draft"
            elif fault == "wrong_episode":
                event["episode_id"] = "ep_other"
            injected.append(name)
        write(directory, event)

    with monkeypatch.context() as patch:
        patch.setattr(runtime_bridge, "write_event", intercept)
        assert command.resume() == command.episode
    assert injected == ["tool.authz.denied"]
    assert not command.entries() and command.target.read_text() == "changed"
    command.target.unlink()
    command.release()
    again = approvals.pending_review(command.episode)
    assert again["checkpoint_id"] != command.checkpoint
    assert again["invocation"] == command.review["invocation"]
    return again


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "false_as_integer",
        "wrong_parent",
        "wrong_request",
        "wrong_draft",
        "wrong_episode",
        "wrong_decision",
        "wrong_review",
        "wrong_candidate",
        "earlier_unresolved_start",
        "missing_approval_parent",
        "dispatch_on_start",
        "conflicting_denial",
    ],
)
@pytest.mark.parametrize("route", ["decision", "resume"])
def test_denial_proof_across_a_new_checkpoint(command, monkeypatch, fault, route):
    """A new checkpoint can bind an invalid history. Verify the attempt itself."""

    again = repause(command, monkeypatch, fault)
    before = snapshot(command.root)
    if fault is None:
        # Once the target is restored the original decision is still current.
        if route == "decision":
            decide(command.episode, again)
        assert (
            ns.resume_run(command.episode, checkpoint_id=again["checkpoint_id"])
            == command.episode
        )
        assert len(command.entries()) == 1 and command.effects() == list(
            command.entries()
        )
        return

    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        if route == "decision":
            decide(command.episode, again)
        else:
            ns.resume_run(command.episode, checkpoint_id=again["checkpoint_id"])
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


def test_later_preflight_denial_supersedes_old_pause(command, monkeypatch):
    from noesis import approvals
    from noesis.infrastructure.tool_invocation.file_command import FileCommandPreflight

    again = repause(command, monkeypatch)
    compute = FileCommandPreflight.compute

    def change_after_resume(self, *, invocation):
        if (
            sum(
                e.get("event_type") == "run.resume"
                for e in ns.events.read(command.episode)
            )
            == 2
        ):
            command.target.write_text("changed")
        return compute(self, invocation=invocation)

    with monkeypatch.context() as patch:
        patch.setattr(FileCommandPreflight, "compute", change_after_resume)
        ns.resume_run(command.episode, checkpoint_id=again["checkpoint_id"])
    assert not command.entries()
    events = list(ns.events.read(command.episode))
    names = [e["payload"].get("event_name") for e in events]
    assert names.count("tool.execution.started") == 1
    assert names.count("tool.authz.denied") == 2
    command.target.unlink()
    latest = approvals.pending_review(command.episode)
    assert latest["checkpoint_id"] != again["checkpoint_id"]
    decide(command.episode, latest)
    ns.resume_run(command.episode, checkpoint_id=latest["checkpoint_id"])
    assert len(command.entries()) == 1 and command.effects() == list(command.entries())


@pytest.mark.parametrize("tail", ["dispatch", "act", "receipt", "termination"])
def test_contradictory_tail_after_denial(command, monkeypatch, tail):
    from uuid import uuid4

    again = repause(command, monkeypatch)
    events = list(ns.events.read(command.episode))
    denial = next(
        e for e in events if e["payload"].get("event_name") == "tool.authz.denied"
    )
    extra = {**denial, "id": str(uuid4()), "caused_by": events[-1]["id"]}
    if tail == "dispatch":
        extra["payload"]["dispatched"] = True
    elif tail == "act":
        extra.update(
            phase="act",
            payload={"outcome": "ok", "x-tool_draft_id": denial["payload"]["draft_id"]},
        )
    elif tail == "receipt":
        extra["payload"]["event_name"] = "tool.execution.succeeded"
    else:
        extra.update(phase="terminate", payload={"status": "ok"})
    with (command.root / "events.jsonl").open("a") as trace:
        trace.write(json.dumps(extra) + "\n")
    before = snapshot(command.root)
    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        decide(command.episode, again)
    with pytest.raises(RunLifecycleError, match="(?i)reconcil"):
        ns.resume_run(command.episode, checkpoint_id=again["checkpoint_id"])
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


@pytest.mark.parametrize("damage", ["absent", "anchor", "state", "prefix"])
def test_denial_requires_an_intact_checkpoint(command, monkeypatch, damage):
    from noesis.domain.run_lifecycle import (
        CheckpointConsistencyError,
        CheckpointNotFoundError,
    )

    again = repause(command, monkeypatch)
    pointer = command.root / "checkpoints" / again["checkpoint_id"] / "checkpoint.json"
    error = CheckpointConsistencyError
    if damage == "absent":
        pointer.unlink()
        error = CheckpointNotFoundError
    else:
        key = {
            "anchor": "last_event_id",
            "state": "state_hash",
            "prefix": "artifact_manifest_hash",
        }[damage]
        pointer.write_text(
            json.dumps({**json.loads(pointer.read_bytes()), key: "changed"})
        )
    before = snapshot(command.root)
    with pytest.raises(error, match="(?i)reconcil"):
        ns.interrupt(command.episode)
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


def test_unresolved_start_precedes_graph_resolution_and_keeps_inspection(command):
    from noesis import approvals

    stop_at(command, "intent")
    before = snapshot(command.root)
    assert approvals.pending_review(command.episode) == command.review

    def factory():
        pytest.fail("an unresolved attempt must not load another graph")

    with pytest.raises(
        RunLifecycleError, match="reconcile external effects independently"
    ) as failure:
        ns.resume_run(command.episode, checkpoint_id=command.checkpoint, using=factory)
    assert "does not authorize redispatch" in str(failure.value)
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()
