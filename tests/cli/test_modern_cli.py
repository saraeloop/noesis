from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from noesis.cli import main as cli_main
from noesis.cli.context import GlobalOptions
from noesis.runtime.paths import resolve_noesis_paths


class _DummySummary:
    def __init__(self, payload: dict) -> None:
        self._payload = payload

    def read(self, episode_id: str, context=None):  # noqa: D401 - test helper
        return dict(self._payload)


class _DummyEvents:
    def __init__(self, events: list[dict]) -> None:
        self._events = events

    def read(self, episode_id: str, context=None, stream: bool = False):
        return list(self._events)


class _DummyNS:
    def __init__(self, summary: dict, events: list[dict]) -> None:
        self.summary = _DummySummary(summary)
        self.events = _DummyEvents(events)

    def run(self, *, task: str, context=None, workspace=None, process=None, verify=None):
        return "ep_test"


def _fake_context(summary: dict, events: list[dict], runs_dir: Path):
    ns = _DummyNS(summary, events)
    config_snapshot = SimpleNamespace(runs_dir=runs_dir, to_mapping=lambda: {})
    runtime_context = SimpleNamespace()
    return SimpleNamespace(
        options=GlobalOptions(),
        config={},
        isatty=False,
        version="1.0.0",
        runtime_context=runtime_context,
        config_snapshot=config_snapshot,
        episode_layout=resolve_noesis_paths(workspace=None, runs_dir=runs_dir),
        session=None,
        ns=ns,
    )


def test_cli_run_prints_summary(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    summary = {
        "episode_id": "ep_test",
        "task": "Run task",
        "started_at": "2025-01-01T00:00:00Z",
        "duration_sec": 1.2,
        "adapter_result": "success",
        "outcome": "success_unverified",
        "verification": {"provided": False, "passed": None, "assertions": [], "workspace_diff": None, "error": None},
        "flags": {"mode": "off"},
        "metrics": {"success": 1, "plan_adherence": 1.0, "veto_count": 0, "tool_coverage": 1.0},
    }
    events = []
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        "noesis.cli.__main__.build_context",
        lambda options, port_specs: _fake_context(summary, events, tmp_path),
    )
    code = cli_main(["run", "Run task"])
    out = capsys.readouterr().out
    assert code == 0
    assert "Agent" in out
    assert "Verify" in out
    assert "Outcome" in out
    assert "noesis view ep_test" in out


def test_view_strict_validates_and_preserves_json(demo_run: Path, tmp_path: Path, capsys) -> None:
    assert cli_main(["view", str(demo_run), "--fail-on-invalid", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"] == []
    (tmp_path / "summary.json").write_bytes((demo_run / "summary.json").read_bytes())
    (tmp_path / "events.jsonl").write_text('{}\n', encoding="utf-8")
    assert cli_main(["view", str(tmp_path), "--fail-on-invalid", "--json"]) == 1
    issues = json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]
    assert any("events.jsonl" in issue for issue in issues)


def test_cli_view_compact_and_verbose(monkeypatch: pytest.MonkeyPatch, capsys, tmp_path: Path) -> None:
    summary = {
        "episode_id": "ep_test",
        "task": "View task",
        "started_at": "2025-01-01T00:00:00Z",
        "duration_sec": 2.4,
        "adapter_result": "success",
        "outcome": "success_unverified",
        "verification": {"provided": False, "passed": None, "assertions": [], "workspace_diff": None, "error": None},
        "flags": {"mode": "off"},
        "metrics": {"success": 1, "plan_adherence": 1.0, "veto_count": 0, "tool_coverage": 1.0},
    }
    events = [
        {"timestamp": "2025-01-01T00:00:00Z", "episode_id": "ep_test", "phase": "start", "payload": {"task": "View task"}},
        {"timestamp": "2025-01-01T00:00:01Z", "episode_id": "ep_test", "phase": "terminate", "payload": {"status": "ok"}},
    ]
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setattr(
        "noesis.cli.__main__.build_context",
        lambda options, port_specs: _fake_context(summary, events, tmp_path),
    )

    code = cli_main(["view", "ep_test"])
    out = capsys.readouterr().out
    assert code == 0
    assert "KPIs" not in out
    assert "Timeline" not in out
    assert "Summary" in out
    assert "Execution:" in out
    assert "Changed Files" not in out

    code = cli_main(["view", "ep_test", "--verbose"])
    out = capsys.readouterr().out
    assert code == 0
    assert "KPIs" in out
    assert "Timeline" in out


@pytest.mark.parametrize("change", ["missing", "invalid", "identity", "contradiction", "candidate",
                                    "empty", "malformed", "act_after_veto"])
def test_strict_governance_negative_evidence(demo_run, tmp_path, capsys, change):
    from shutil import copytree

    demo_run = copytree(demo_run, tmp_path / "copy")
    path = demo_run / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    governance = next(e for e in events if e["phase"] == "governance")
    payload = governance["payload"]
    if change == "missing":
        del payload["decision"]
    elif change == "invalid":
        payload["decision"] = "maybe"
    elif change == "identity":
        payload["decision_id"] = " "
    elif change == "contradiction":
        payload["enforced"] = False
    elif change == "candidate":
        events = [e for e in events if e["phase"] != "action_candidate"]
    elif change == "act_after_veto":
        events.insert(events.index(governance) + 1, {
            **governance, "id": "unexpected", "phase": "act", "payload": {"outcome": "ok", "synthetic": True},
        })
    data = "".join(json.dumps(e) + "\n" for e in events)
    path.write_text({"empty": "", "malformed": "{\n"}.get(change, data))
    assert cli_main(["view", str(demo_run), "--fail-on-invalid", "--json"]) == 1
    assert json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]


@pytest.mark.parametrize("file", ["state.json", "summary.json", "final.json", "events.jsonl"])
def test_strict_consistency_on_sealed_failure(tmp_path, capsys, file):
    import noesis as ns

    def fail(task):
        raise RuntimeError("error")

    original = ns.get()
    try:
        ns.set(runs_dir=str(tmp_path), planner_mode="minimal", governance_mode="enforce")
        episode = ns.solve("Check record", using=fail, intuition=False)
        root = Path(ns.paths(episode)["dir"])
    finally:
        ns.set(**original)
    cmd = ["view", str(root), "--fail-on-invalid", "--json"]
    assert cli_main(cmd) == 0
    assert not json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]
    path = root / file
    if file == "events.jsonl":
        events = [json.loads(line) for line in path.read_text().splitlines()]
        next(e for e in events if e["phase"] == "terminate")["payload"]["status"] = "ok"
        path.write_text("".join(json.dumps(e) + "\n" for e in events))
    else:
        artifact = json.loads(path.read_text())
        if file == "state.json":
            artifact["outcomes"]["status"] = "ok"
        elif file == "summary.json":
            artifact.update(adapter_result="success", outcome="success_unverified")
        else:
            artifact.update(outcome="success", verification_status="unverified")
        path.write_text(json.dumps(artifact))
    assert cli_main(cmd) == 1
    assert json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]


@pytest.mark.parametrize("change", ["fail_closed", "mode", "missing_approval", "decision", "missing_dispatch",
                                    "state_action", "missing_first_governance", "timestamp"])
def test_strict_prepared_evidence_requires_consistent_authority(tmp_path, capsys, change):
    from datetime import datetime, timedelta, timezone
    import sys
    import noesis as ns
    from noesis import approvals

    original = ns.get()
    try:
        ns.set(runs_dir=str(tmp_path), planner_mode="minimal", governance_mode="enforce",
               governance_failure_policy="fail_closed")
        episode = approvals.prepare_subprocess(
            "Inspect record", argv=[sys.executable, "-I", "-c", "pass"], target=tmp_path / "target",
        )
        root = Path(ns.paths(episode)["dir"])
        cmd = ["view", str(root), "--fail-on-invalid", "--json"]
        assert cli_main(cmd) == 0
        assert not json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]
        review = approvals.pending_review(episode)
        approvals.record_decision(
            episode, review=review, approved=True, approver_id="host",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
    finally:
        ns.set(**original)
    assert cli_main(cmd) == 0
    assert not json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]
    path = root / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    decisions = [e for e in events if e["phase"] == "governance"]
    if change == "fail_closed":
        decisions[-1]["payload"].update(decision="audit", error={"type": "RuntimeError", "message": "boom"})
    elif change == "mode":
        decisions[-1]["payload"].update(mode="audit", decision="veto")
    elif change == "missing_first_governance":
        events.remove(decisions[0])
    elif change == "missing_approval":
        events = [e for e in events if e["payload"].get("event_name") != "tool.approved"]
    elif change == "missing_dispatch":
        events = [e for e in events if not e["payload"].get("event_name", "").startswith("tool.execution.")]
    elif change == "timestamp":
        decisions[-1]["timestamp"] = "invalid"
    elif change == "decision":
        result = next(e for e in events if e["payload"].get("event_name") == "tool.execution.succeeded")
        result["payload"]["decision_id"] = "other"
    else:
        state_path = root / "state.json"
        state = json.loads(state_path.read_text())
        state["outcomes"]["actions"][0]["result_status"] = "failed"
        state_path.write_text(json.dumps(state))
    path.write_text("".join(json.dumps(e) + "\n" for e in events))
    assert cli_main(cmd) == 1
    assert json.loads(capsys.readouterr().out)["dashboard"]["validation_issues"]
