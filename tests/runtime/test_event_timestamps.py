"""Native envelopes use UTC. A measured completion still owns its exact spelling."""

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from noesis.domain.state import CognitiveEvent, CognitiveVerb
from noesis.runtime import events
from noesis.runtime.determinism import DeterministicClock, DeterministicRNG
from noesis.runtime.session import SessionBuilder
from noesis.trace.events import read_events, write_cognitive_event, write_event
from noesis.usecases.memory_sync import _write_memory_event
from noesis.usecases.tool_invocation.runtime_bridge import RuntimeToolEventRecorder


@pytest.mark.parametrize(("source", "expected"), [
    ("2026-12-30T20:00:00Z", "2026-12-30T20:00:00+00:00"),
    ("2026-12-30T20:00:00.000000+00:00", "2026-12-30T20:00:00+00:00"),
    ("2026-12-30T20:00:00.012Z", "2026-12-30T20:00:00.012000+00:00"),
    ("2026-12-31T01:30:00.000005+05:30", "2026-12-30T20:00:00.000005+00:00"),
    ("2026-12-30T16:00:00-04:00", "2026-12-30T20:00:00+00:00"),
])
def test_native_event_uses_one_sample_and_preserves_payload(tmp_path, source, expected):
    clock = Mock(return_value=source)
    events.observe_event(tmp_path, "ep", task="test", tags={}, now_fn=clock)
    clock.assert_called_once_with()
    event, = read_events(tmp_path)
    assert event["timestamp"] == expected
    assert event["payload"]["timestamp"] == source


@pytest.mark.parametrize("prior", [
    "2026-12-30T20:00:00Z", "2026-12-30T20:00:00+00:00", "2026-12-31T01:30:00+05:30",
])
def test_historical_prefix_ties_and_regression(tmp_path, prior):
    write_event(tmp_path, {"id": "old", "episode_id": "ep", "phase": "start",
                           "timestamp": prior, "evidence_ids": [], "payload": {}})
    path = tmp_path / "events.jsonl"
    before = path.read_bytes()
    clock = Mock(side_effect=[
        "2026-12-30T16:00:00-04:00",  # tied instant
        "2026-12-30T19:59:59.999999Z",  # existing non-metric clamp
        "2026-12-30T20:00:00.000001Z",
    ])
    resume = events.runtime_lifecycle_event(
        tmp_path, "ep", event_type="run.resume", payload={"status": "resuming"}, caused_by="old", now_fn=clock,
    )
    tool = RuntimeToolEventRecorder("ep", tmp_path, initial_cause=str(resume), now_fn=clock)
    tool.record(run_id="ep", request_id="r", event_name="tool.requested", payload={"received": prior})
    events.terminate_event(tmp_path, "ep", {"status": "ok"}, now_fn=clock)
    assert clock.call_count == 3
    assert path.read_bytes().startswith(before)
    old, tied, regressed, later = read_events(tmp_path)
    assert old["timestamp"] == regressed["payload"]["received"] == prior
    assert tied["timestamp"] == regressed["timestamp"] == "2026-12-30T20:00:00+00:00"
    assert tied["caused_by"] == old["id"] and regressed["caused_by"] == tied["id"]
    assert later["timestamp"] == "2026-12-30T20:00:00.000001+00:00"


def test_measured_completion_wins_and_regression_does_not_append(tmp_path):
    events.start_event(tmp_path, "ep", {}, now_fn=lambda: "2026-12-30T20:00:00Z")
    metrics = {"started_at": "2026-12-31T01:29:59.990+05:30",
               "completed_at": "2026-12-31T01:30:00+05:30", "duration_ms": 10.125}
    before = dict(metrics)
    clock = Mock(return_value="2026-12-31T20:00:00+00:00")
    events.direction_event(tmp_path, "ep", {}, metrics=metrics, now_fn=clock)
    measured = read_events(tmp_path)[-1]
    assert measured["timestamp"] == before["completed_at"]
    assert measured["metrics"] == metrics == before
    path = tmp_path / "events.jsonl"
    prefix = path.read_bytes()
    earlier = dict(metrics, completed_at="2026-12-31T01:29:59.999999+05:30")
    with pytest.raises(ValueError, match="older than prior"):
        events.direction_event(tmp_path, "ep", {}, metrics=earlier, now_fn=clock)
    assert path.read_bytes() == prefix and clock.call_count == 2


def test_direct_trace_input_keeps_original_spelling(tmp_path):
    instant = datetime(2026, 12, 30, 20, tzinfo=timezone(-timedelta(hours=4)))
    write_cognitive_event(tmp_path, CognitiveEvent(
        episode_id="ep", verb=CognitiveVerb.INTERPRET, payload={"signals": []}, timestamp=instant,
    ))
    event, = read_events(tmp_path)
    assert event["timestamp"] == instant.isoformat()


def test_memory_observation_can_clamp_to_historical_offset(tmp_path):
    write_event(tmp_path, {"timestamp": "2099-03-01T01:00:00+01:00", "episode_id": "ep",
                           "phase": "start", "payload": {}, "evidence_ids": []})
    _write_memory_event(tmp_path, "ep", {"status": "skipped"})
    assert read_events(tmp_path)[-1]["timestamp"] == "2099-03-01T00:00:00+00:00"


@pytest.mark.parametrize("tick", [0, 5])
def test_seeded_offset_preserves_measured_phases_and_act_identity(tmp_path, tick):
    start = datetime(2025, 1, 1, 5, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    session = SessionBuilder().with_determinism(
        clock=DeterministicClock(start_at=start, tick_ms=tick),
        rng=DeterministicRNG(seed=999), episode_timestamp_ms=1735689600000,
    ).build()
    session.configure(runs_dir=str(tmp_path), governance_mode="enforce", planner_mode="minimal", learn_mode="off")
    eid = session.run("inspect", intuition=False)
    folder = tmp_path / ".noesis" / "episodes" / eid
    rows = read_events(folder)
    assert {"start", "action_candidate", "governance", "act", "terminate", "insight", "memory"} <= {
        row["phase"] for row in rows
    }
    for row in rows:
        stamp = row["timestamp"]
        if "metrics" in row:
            assert stamp == row["metrics"]["completed_at"]
        else:
            assert stamp == datetime.fromisoformat(stamp).astimezone(timezone.utc).isoformat()
    acts = [row for row in rows if row["phase"] == "act" and not row["payload"].get("synthetic")]
    assert acts and all(row["timestamp"].endswith("+05:30") for row in acts)
    actions = json.loads((folder / "state.json").read_bytes())["outcomes"]["actions"]
    assert [a["timestamp"] for a in actions] == [row["timestamp"] for row in acts]


def test_wall_clock_envelopes_cover_pause_and_terminal(tmp_path):
    import noesis as ns

    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path), planner_mode="minimal", learn_mode="off",
                      governance_mode="enforce", governance_pause_on_veto=True)
    with ns.session_provider().use(session):
        eid = ns.run("Danger", intuition=False)
        folder = tmp_path / ".noesis" / "episodes" / eid
        paused = read_events(folder)
        checkpoint, = [row for row in paused if row.get("event_type") == "run.checkpoint"]
        prefix = (folder / "events.jsonl").read_bytes()
        session.configure(governance_pause_on_veto=False)
        ns.resume_run(eid, checkpoint_id=checkpoint["payload"]["checkpoint_id"])
    assert (folder / "events.jsonl").read_bytes().startswith(prefix)
    rows = read_events(folder)
    assert {"run.interrupt", "run.checkpoint", "run.resume", "run.state_projection"} <= {
        row.get("event_type") for row in rows
    }
    assert {"direction", "start", "terminate", "insight", "memory"} <= {row["phase"] for row in rows}
    for row in rows:
        stamp = row["timestamp"]
        assert stamp == datetime.fromisoformat(stamp).astimezone(timezone.utc).isoformat()


def test_runtime_clock_cannot_infer_a_local_timezone(tmp_path):
    with pytest.raises(ValueError, match="UTC offset"):
        events.start_event(tmp_path, "ep", {}, now_fn=lambda: "2025-01-01T12:00:00")
    assert not (tmp_path / "events.jsonl").exists()


@pytest.mark.parametrize("tick_ms", [0, 5])
@pytest.mark.parametrize("zone", ["+05:30", "-04:00"])
def test_resumed_measurement_keeps_the_producer_offset(tmp_path, tick_ms, zone):
    import noesis as ns

    start = datetime.fromisoformat("2025-01-01T05:30:00" + zone)
    session = SessionBuilder().with_determinism(
        clock=DeterministicClock(start_at=start, tick_ms=tick_ms),
        rng=DeterministicRNG(seed=999),
        episode_timestamp_ms=1735689600000,
    ).build()
    session.configure(runs_dir=str(tmp_path), planner_mode="minimal", learn_mode="off",
                      governance_mode="enforce", governance_pause_on_veto=True)
    journal = tmp_path / "effects"

    def graph(task):
        with journal.open("a") as stream:
            stream.write("called\n")
        return task

    with ns.session_provider().use(session):
        eid = ns.solve(task="Danger", using=graph, intuition=False)
        folder = tmp_path / ".noesis" / "episodes" / eid
        paused = read_events(folder)
        checkpoint, = [row for row in paused if row.get("event_type") == "run.checkpoint"]
        assert not journal.exists()
        prefix = (folder / "events.jsonl").read_bytes()
        session.configure(governance_mode="audit")
        ns.resume_run(eid, checkpoint_id=checkpoint["payload"]["checkpoint_id"], using=graph)

    assert journal.read_text() == "called\n"
    assert (folder / "events.jsonl").read_bytes().startswith(prefix)
    resumed = read_events(folder)[len(paused):]
    act, = [row for row in resumed if row["phase"] == "act" and not row["payload"].get("synthetic")]
    action, = json.loads((folder / "state.json").read_bytes())["outcomes"]["actions"]
    assert act["timestamp"] == action["timestamp"] == act["metrics"]["completed_at"]
    assert act["timestamp"].endswith(zone)
    assert datetime.fromisoformat(resumed[0]["timestamp"]) == datetime.fromisoformat(paused[-1]["timestamp"])
    assert act["metrics"]["duration_ms"] == tick_ms


@pytest.mark.parametrize(("month", "day", "micros"), [(11, 2, 930000), (3, 9, 975000)])
def test_resumed_ticks_keep_fixed_offset_across_clock_changes(month, day, micros):
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    from noesis.core import _init_clock

    try:
        zone = ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        pytest.skip("system time zone data unavailable")
    start = datetime(2025, month, day, 1, 59, 59, micros, tzinfo=zone)
    floor = start.astimezone(timezone.utc) + timedelta(milliseconds=55)
    config = Mock(clock=DeterministicClock(start_at=start, tick_ms=5))
    clock, _ = _init_clock(config, resume_at=floor)
    assert clock is not None
    for tick in range(6):
        stamp = clock.now()
        assert stamp.utcoffset() == start.utcoffset()
        assert stamp.astimezone(timezone.utc) == floor + timedelta(milliseconds=5 * tick)
