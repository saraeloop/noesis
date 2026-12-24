"""Reader compatibility while the live summary writer still emits 1.3.0."""
import json
from importlib.resources import files
from pathlib import Path
from shutil import copytree

import pytest
from jsonschema import Draft202012Validator

from noesis.cli.commands.explain import _build_explain_vm
from noesis.cli.view_models import build_episode_dashboard, build_episode_dashboard_from_payloads
from noesis.trace.schema import SUMMARY_SCHEMA_VERSION


@pytest.fixture
def veto(demo_run):
    return {
        "summary": json.loads((demo_run / "summary.json").read_text()),
        "events": [json.loads(line) for line in (demo_run / "events.jsonl").read_text().splitlines()],
    }


def test_packaged_reader_schemas():
    assert SUMMARY_SCHEMA_VERSION == "1.3.0"
    root = files("noesis.trace.schemas") / "summary"
    for version in ("1.2.0", "1.3.0", "2.0.0"):
        raw = (root / f"{version}.json").read_bytes()
        Draft202012Validator.check_schema(json.loads(raw))
        if version != "2.0.0":
            assert raw == (Path(__file__).parents[2] / "docs/schema/summary" / f"{version}.json").read_bytes()
    expected = json.loads((root / "1.3.0.json").read_bytes())
    expected["$schema_version"] = expected["properties"]["schema_version"]["const"] = "2.0.0"
    expected["properties"]["outcome"]["enum"].append("vetoed")
    assert json.loads((root / "2.0.0.json").read_bytes()) == expected


@pytest.mark.parametrize("version,outcome", [("1.3.0", "error"), ("2.0.0", "vetoed")])
@pytest.mark.parametrize("passed", [None, True, False])
def test_veto_is_independent_of_assertions(veto, version, outcome, passed):
    summary = veto["summary"]
    summary.update(schema_version=version, outcome=outcome)
    if passed is not None:
        summary["verification"].update(provided=True, passed=passed, assertions=[{"name": "check", "passed": passed}])
    before = json.dumps(veto)
    view = build_episode_dashboard_from_payloads(**veto, validate=True)
    assert view.validation_issues == []
    assert view.header.status_label == view.execution_map.outcome.status == "VETOED"
    assert view.verification.outcome.status == "vetoed"
    assert view.verification.adapter_result == "skipped"
    assert view.verification.passed is passed
    assert view.verification.provided is (passed is not None)
    assert _build_explain_vm(summary["episode_id"], **veto).status == "vetoed"
    assert json.dumps(veto) == before


@pytest.mark.parametrize("change", [
    "missing", "future", "old-enum", "wrong-v2", "act", "foreign", "no-decision", "no-termination",
    "audit", "policy", "reordered", "adapter", "assertion", "resume", "raw-status",
])
def test_conflicts_never_display_a_veto(veto, change):
    summary, events = veto.values()
    decision = next(e for e in events if e["phase"] == "governance")
    termination = next(e for e in events if e["phase"] == "terminate")
    if change == "missing":
        del summary["schema_version"]
    elif change == "future":
        summary.update(schema_version="9.0.0", outcome="vetoed")
    elif change == "old-enum":
        summary.update(outcome="vetoed")
    elif change == "wrong-v2":
        summary.update(schema_version="2.0.0")
    elif change == "adapter":
        summary.update(schema_version="2.0.0", outcome="vetoed", adapter_result="success")
    elif change == "assertion":
        summary["verification"].update(provided=True, passed=False, assertions=[{"name": "check", "passed": True}])
    elif change == "act":
        events.append(dict(termination, id="unexpected", phase="act", payload={"synthetic": True, "outcome": "ok"}))
    elif change == "foreign":
        decision["episode_id"] = "ep_foreign"
    elif change == "no-decision":
        events.remove(decision)
    elif change == "no-termination":
        events.remove(termination)
    elif change == "audit":
        decision["payload"].update(mode="audit", enforced=False)
    elif change == "policy":
        decision["payload"].update(error={"type": "ValueError", "message": "boom"}, enforced=False)
    elif change == "reordered":
        events.remove(decision)
        events.append(decision)
    elif change == "resume":
        events.insert(events.index(termination), dict(decision, phase="runtime", id="later", event_type="run.resume", payload={}))
    elif change == "raw-status":
        summary.update(status="ok")
    for strict in (False, True):
        view = build_episode_dashboard_from_payloads(**veto, validate=strict)
        assert view.header.status_label != "VETOED"
        assert view.execution_map.outcome.status != "VETOED"
        assert view.verification.outcome.status != "vetoed"
        if strict:
            assert view.validation_issues
    assert _build_explain_vm(summary["episode_id"], **veto).status != "vetoed"


@pytest.mark.parametrize("log", ["complete", "missing", "missing-with-state", "empty"])
def test_legacy_view_requires_events_only_in_strict_mode(veto, tmp_path, capsys, log):
    from noesis.cli import main

    summary = veto["summary"]
    summary.update(schema_version="1.2.0", status="vetoed")
    for field in ("adapter_result", "outcome", "verification"):
        del summary[field]
    (tmp_path / "summary.json").write_text(json.dumps(summary))
    if log == "complete":
        (tmp_path / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in veto["events"]))
    elif log == "empty":
        (tmp_path / "events.jsonl").write_text("")
    elif log == "missing-with-state":
        state = {"episode": {"id": summary["episode_id"]}, "outcomes": {"status": "vetoed"}}
        (tmp_path / "state.json").write_text(json.dumps(state))

    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    for strict in (False, True):
        args = ["view", str(tmp_path), "--json"]
        if strict:
            args.append("--fail-on-invalid")
        invalid = strict and log != "complete"
        assert main(args) == (1 if invalid else 0)
        dashboard = json.loads(capsys.readouterr().out)["dashboard"]
        assert dashboard["header"]["status_label"] == "VETOED"
        issue = "events.jsonl is empty" if log == "empty" else "events.jsonl missing"
        assert dashboard["validation_issues"] == ([issue] if invalid else [])
    assert before == {p.name: p.read_bytes() for p in tmp_path.iterdir()}


def test_summary_only_never_promotes_legacy_counts(veto):
    summary = veto["summary"]
    assert build_episode_dashboard_from_payloads(summary=summary, events=[]).header.status_label == "ERROR"
    summary.update(schema_version="2.0.0", outcome="vetoed")
    assert build_episode_dashboard_from_payloads(summary=summary, events=[]).header.status_label == "VETOED"
    summary.update(adapter_result="error")
    assert build_episode_dashboard_from_payloads(summary=summary, events=[]).header.status_label != "VETOED"


@pytest.mark.parametrize("field", ["process_id", "run_index", "episode_id", "outcome", "verification_status"])
def test_final_conflicts_suppress_veto_even_without_strict_mode(demo_run, tmp_path, field):
    root = copytree(demo_run, tmp_path / "run")
    summary = json.loads((root / "summary.json").read_text())
    episode = summary["episode_id"]
    summary["process"] = {"id": "proc", "run_index": 1}
    (root / "summary.json").write_text(json.dumps(summary))
    state = {"episode": {"id": episode}, "outcomes": {"status": "vetoed"}, "process": summary["process"]}
    (root / "state.json").write_text(json.dumps(state))
    final = dict(process_id="proc", run_index=1, episode_id=episode, outcome="vetoed", verification_status="not_applicable")
    (root / "final.json").write_text(json.dumps(final))
    assert build_episode_dashboard(root, validate=True).validation_issues == []
    final[field] = 2 if field == "run_index" else "other"
    (root / "final.json").write_text(json.dumps(final))
    assert build_episode_dashboard(root).header.status_label != "VETOED"
    assert build_episode_dashboard(root, validate=True).validation_issues


def test_legacy_status_is_not_proof(veto):
    summary = veto["summary"]
    summary.update(status="vetoed")
    for events in ([], veto["events"][:-2]):
        assert build_episode_dashboard_from_payloads(summary=summary, events=events).header.status_label == "ERROR"


@pytest.mark.parametrize("version,expected", [("1.2.0", "ok"), ("1.3.0", "ok"), ("2.0.0", "ok"), ("9.0.0", "warn")])
def test_diagnostics_use_declared_version(veto, tmp_path, version, expected):
    from noesis.cli.commands.diagnostics import COMMAND
    from noesis.cli.query import load_episode_dir

    summary = veto["summary"]
    summary.update(schema_version=version)
    if version == "2.0.0":
        summary.update(outcome="vetoed")
    root = load_episode_dir(summary["episode_id"], tmp_path)
    root.mkdir(parents=True)
    (root / "summary.json").write_text(json.dumps(summary))
    assert COMMAND._check_latest_summary(tmp_path).status == expected


@pytest.mark.parametrize("version,outcome", [("1.3.0", "error"), ("2.0.0", "vetoed")])
def test_cli_preserves_raw_record_and_derives_display(demo_run, tmp_path, version, outcome, capsys):
    import noesis as ns
    from noesis.cli import main

    original = ns.get()
    try:
        ns.set(runs_dir=str(tmp_path))
        summary = json.loads((demo_run / "summary.json").read_text())
        summary.update(schema_version=version, outcome=outcome)
        episode = summary["episode_id"]
        root = copytree(demo_run, Path(ns.paths(episode)["dir"]))
        (root / "summary.json").write_text(json.dumps(summary))
        before = {p.name: p.read_bytes() for p in root.iterdir()}

        def invoke(*args):
            assert main(list(args)) == 0
            out = capsys.readouterr().out
            return json.loads(out) if "-j" in args else out

        assert ns.summary.read(episode) == invoke("show", episode, "-j") == summary
        assert invoke("list", "-j") == ns.list_runs()
        row = invoke("ps", "-j")["episodes"][0]
        assert row["status"] == "vetoed" and row["outcome"] == outcome
        assert invoke("view", episode, "-j", "--fail-on-invalid")["dashboard"]["header"]["status_label"] == "VETOED"
        assert "VETOED" in invoke("view", episode).splitlines()[0]
        assert invoke("explain", episode, "-j")["status"] == "vetoed"
        assert "VETOED" in invoke("explain", episode).split("Task:")[0]
        assert before == {p.name: p.read_bytes() for p in root.iterdir()}
    finally:
        ns.set(**original)


def test_explicit_summary_only_rejects_conflicting_status(veto):
    summary = veto["summary"]
    summary.update(schema_version="2.0.0", outcome="vetoed", status="ok")
    view = build_episode_dashboard_from_payloads(summary=summary, events=[])
    assert view.header.status_label == "ERROR"
    assert view.validation_issues


@pytest.mark.parametrize("events,status", [
    ([], "unknown"),
    ([{"phase": "runtime", "event_type": "run.interrupt", "payload": {"status": "interrupted"}}], "interrupted"),
])
def test_no_terminal_status_for_incomplete_episode(events, status):
    assert _build_explain_vm("ep_test", {}, events).status == status


@pytest.mark.parametrize("bad", ["process", "state_process", "outcomes", "episode", "run_index"])
def test_malformed_provenance_is_diagnostic(veto, bad):
    summary = veto["summary"]
    state = {"episode": {"id": summary["episode_id"]}, "outcomes": {"status": "vetoed"}}
    if bad == "process":
        summary["process"] = 42
    elif bad == "state_process":
        state["process"] = []
    elif bad == "run_index":
        summary["process"] = {"id": "proc", "run_index": True}
    else:
        state[bad] = None
    view = build_episode_dashboard_from_payloads(**veto, state=state, validate=True)
    assert view.header.status_label != "VETOED" and view.validation_issues


@pytest.mark.parametrize("version,outcome", [("1.3.0", "error"), ("2.0.0", "vetoed")])
@pytest.mark.parametrize("change", ["summary", "state", "final", "run.interrupt", "run.checkpoint", "insight"])
def test_terminal_identity_and_late_conflicts(veto, version, outcome, change):
    from noesis.cli.terminal import read_terminal

    summary = veto["summary"]
    summary.update(schema_version=version, outcome=outcome)
    episode = summary["episode_id"]
    veto["state"] = {"episode": {"id": episode}, "outcomes": {"status": "vetoed"}}
    veto["final"] = {"episode_id": episode, "outcome": "vetoed", "verification_status": "not_applicable"}
    assert read_terminal(**veto, validate=True) == ("vetoed", [])
    if change in ("summary", "state"):
        veto[change]["process"] = {"run_id": "ep_foreign"}
    elif change == "final":
        veto["final"]["run_id"] = "ep_foreign"
    elif change == "insight":
        veto["events"][-1]["payload"]["metrics"] = None
    else:
        last = veto["events"][-1]
        payload = {"kind": change, "status": "interrupted", "reason": "paused"}
        if change == "run.checkpoint":
            payload = {"kind": change, "status": "paused", "checkpoint_id": "chk_1",
                       "checkpoint_path": "checkpoints/chk_1/checkpoint.json", "event_offset": len(veto["events"])}
        veto["events"].append(dict(last, phase="runtime", event_type=change, id="late", caused_by=last["id"], payload=payload))
    status, issues = read_terminal(**veto, validate=True)
    assert status == "error" and issues


@pytest.mark.parametrize("process", [
    {"id": "foreign", "run_index": 1}, {"id": "proc", "run_index": 2},
    {"id": "proc", "run_index": True}, {"id": "proc", "run_index": 1.0},
])
def test_ps_cannot_borrow_a_veto_from_another_allocation(veto, tmp_path, process):
    from noesis.cli.query import load_episode_dir
    from noesis.cli.terminal import display_rows

    summary = veto["summary"]
    summary["process"] = {"id": "proc", "run_index": 1}
    root = load_episode_dir(summary["episode_id"], tmp_path)
    root.mkdir(parents=True)
    (root / "summary.json").write_text(json.dumps(summary))
    (root / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in veto["events"]))
    row = {"episode_id": summary["episode_id"], "outcome": "error", "process": process}
    assert display_rows([row], tmp_path)[0]["status"] == "error"
    assert display_rows([dict(row, process=summary["process"])], tmp_path)[0]["status"] == "vetoed"
    assert "status" not in row


@pytest.mark.parametrize("key,value", [
    ("act_count", 1), ("veto_count", 0), ("act_count", False), ("veto_count", True),
])
def test_conflicting_insight_metrics_suppress_veto(veto, key, value):
    veto["events"][-1]["payload"]["metrics"][key] = value
    view = build_episode_dashboard_from_payloads(**veto, validate=True)
    assert view.header.status_label == "ERROR"
    assert any(key in issue for issue in view.validation_issues)
