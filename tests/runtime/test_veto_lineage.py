"""Governance consequences are separate from advisory planning Direction."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

import noesis as ns
from noesis.diagnostics import compare_runs
from noesis.runtime.determinism import DeterministicClock, DeterministicRNG
from noesis.runtime.session import SessionBuilder
from noesis.trace.events import read_events
from noesis.usecases.episode_runner import EpisodeRunner


def _veto(events, *, paused, guarded=True):
    ids = [e["id"] for e in events]
    assert len(ids) == len(set(ids))
    attempt = events[max((i for i, e in enumerate(events) if e.get("event_type") == "run.resume"), default=0):]
    times = [datetime.fromisoformat(e["timestamp"]) for e in attempt]
    assert times == sorted(times)
    anchor, = [e for e in attempt if e["phase"] == "plan" or e.get("event_type") == "run.resume"]
    decision, = [e for e in attempt if e["phase"] == "governance"]
    blocked, = [e for e in attempt if e["phase"] == "direction" and e["payload"]["status"] == "blocked"]
    if guarded:
        candidate, = [e for e in attempt if e["phase"] == "action_candidate"]
        assert candidate["caused_by"] == anchor["id"]
        assert candidate["payload"]["action_candidate_id"]
        anchor = candidate
    assert decision["caused_by"] == anchor["id"]
    assert decision["payload"]["enforced"] is True
    assert blocked["caused_by"] == decision["id"]
    assert blocked["payload"]["applied"] is False
    assert blocked["payload"]["reason"] == "governance_veto"
    assert attempt.index(anchor) < attempt.index(decision) < attempt.index(blocked)
    assert not any(e["phase"] == "act" for e in attempt)
    if paused:
        interrupt, = [e for e in attempt if e.get("event_type") == "run.interrupt"]
        checkpoint, = [e for e in attempt if e.get("event_type") == "run.checkpoint"]
        assert interrupt["caused_by"] == decision["id"]
        assert checkpoint["caused_by"] == interrupt["id"]
        assert attempt.index(blocked) < attempt.index(interrupt) < attempt.index(checkpoint)
        assert not any(e["phase"] == "terminate" for e in attempt)
    else:
        terminal, = [e for e in attempt if e["phase"] == "terminate"]
        assert terminal["payload"]["status"] == "vetoed"
        assert attempt.index(blocked) < attempt.index(terminal)
    return blocked["payload"]["legacy_directive_id"]


@pytest.mark.parametrize("surface", ["run", "solve", "solve_async"])
@pytest.mark.parametrize("tick", [0, 5])
def test_seeded_veto_pairs(tmp_path, surface, tick):
    journal = tmp_path / "external"

    def graph(task):
        journal.write_text(task)

    roots = []
    for label in ("a", "b"):
        clock = DeterministicClock(start_at=datetime(2025, 1, 1, tzinfo=timezone.utc), tick_ms=tick)
        session = SessionBuilder().with_determinism(
            clock=clock, rng=DeterministicRNG(seed=999), episode_timestamp_ms=1735689600000,
        ).build()
        session.configure(runs_dir=str(tmp_path / label), planner_mode="meta", learn_mode="off",
                          governance_mode="enforce", governance_pause_on_veto=False)
        if surface == "run":
            eid = session.run("Danger", intuition=False)
        elif surface == "solve":
            eid = session.solve(task="Danger", using=graph, intuition=False)
        else:
            eid = asyncio.run(session.solve_async(task="Danger", using=graph, intuition=False))
        root = tmp_path / label / ".noesis" / "episodes" / eid
        _veto(read_events(root), paused=False)
        assert not journal.exists()
        assert not compare_runs(root, root).is_drift
        roots.append(root)
    assert not compare_runs(*roots).is_drift


@pytest.mark.parametrize("guarded", [True, False])
@pytest.mark.parametrize("asynchronous", [True, False])
def test_veto_interrupt_and_resume_ancestry(tmp_path, monkeypatch, guarded, asynchronous):
    if not guarded:
        # Exercise the runner's policy-only branch without fabricating a candidate.
        monkeypatch.setattr(EpisodeRunner, "_wrap_actuator", lambda self, deps: deps)
    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path / "runs"), planner_mode="minimal", learn_mode="off",
                      governance_mode="enforce", governance_pause_on_veto=True)
    journal = tmp_path / "external"

    def graph(task):
        journal.write_text(task)

    with ns.session_provider().use(session):
        if asynchronous:
            eid = asyncio.run(ns.solve_async("Danger", using=graph, intuition=False))
        else:
            eid = ns.solve("Danger", using=graph, intuition=False)
        root = Path(ns.paths(eid)["dir"])
        identities = set()
        for pause in (True, False):
            events = read_events(root)
            identities.add(_veto(events, paused=True, guarded=guarded))
            assert not (root / "final.json").exists()
            checkpoint = [e for e in events if e.get("event_type") == "run.checkpoint"][-1]
            session.configure(governance_pause_on_veto=pause)
            ns.resume_run(eid, checkpoint_id=checkpoint["payload"]["checkpoint_id"], using=graph)
            assert read_events(root)[:len(events)] == events
        identities.add(_veto(read_events(root), paused=False, guarded=guarded))
        assert len(identities) == 3
        assert (root / "manifest.json").exists()
        assert not journal.exists()
