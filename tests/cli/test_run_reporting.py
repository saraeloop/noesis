"""ADR-011 reports the physical episode admitted by this invocation."""
from __future__ import annotations

import json
from pathlib import Path
from shutil import copytree

import pytest

import noesis as ns
from noesis import core
from noesis.cli import main
from noesis.infrastructure.layout import FileSystemLayoutResolver
from noesis.runtime.paths import resolve_noesis_paths


@pytest.fixture
def selected(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path / "default"), learn_mode="off", planner_mode="minimal")
    calls = []

    class Redirect(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append((workspace, runs_dir))
            return resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "selected")

    session.with_ports(layout=(Redirect(), "layout/1.0"))
    with ns.session_provider().use(session):
        yield session, calls, tmp_path / "selected/.noesis/episodes"


def test_redirected_run(selected, tmp_path, capsys):
    _, calls, root = selected
    assert main(["run", "inspect", "--workspace", ".", "-j"]) == 0
    out, err = capsys.readouterr()
    assert not err and len(out.splitlines()) == 1
    result = json.loads(out)
    directory = root / result["episode_id"]
    assert result["episode_dir"] == str(directory)
    assert result["artifacts"] == {
        "summary": "summary.json", "manifest": "manifest.json", "state": "state.json", "events": "events.jsonl",
    }
    assert calls == [(tmp_path, tmp_path / "default")]


@pytest.mark.parametrize("mode", [["-j"], [], ["--force-rich"], ["-q"]])
def test_no_reselection_after_admission(selected, tmp_path, capsys, mode):
    session, calls, root = selected

    class Changing(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append(runs_dir)
            if len(calls) != 1:
                raise AssertionError("layout selected twice")
            return resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "selected")

    session.with_ports(layout=(Changing(), "layout/1.0"))
    assert main(["run", "inspect", *mode]) == 0
    out, err = capsys.readouterr()
    directory, = root.glob("ep_*")
    assert directory.name in out and not err
    assert len(calls) == 1
    if mode == ["-j"]:
        assert json.loads(out)["outcome"] == "success_unverified"
    if mode == ["-q"]:
        assert out == directory.name + "\n"


@pytest.mark.parametrize("mode", [["-j"], [], ["--force-rich"], ["-q"]])
@pytest.mark.parametrize("damage", ["replace", "manifest", "summary", "id", "outcome", "malformed", "link"])
def test_reporting_failure_after_return(selected, tmp_path, monkeypatch, capsys, mode, damage):
    _, calls, root = selected
    original = core._run_episode
    completed = []

    def disrupt(**kwargs):
        eid = original(**kwargs)
        completed.append(eid)
        directory = root / eid
        summary = directory / "summary.json"
        if damage == "replace":
            directory.rename(tmp_path / "original")
            copytree(tmp_path / "original", directory)
        elif damage == "link":
            event = directory / "events.jsonl"
            event.rename(tmp_path / "outside")
            event.symlink_to(tmp_path / "outside")
        elif damage == "malformed":
            summary.write_text("broken")
        elif damage in ("id", "outcome"):
            data = json.loads(summary.read_text())
            data.update({"episode_id": "ep_another"} if damage == "id" else {"outcome": None})
            summary.write_text(json.dumps(data))
        else:
            (directory / (damage + ".json")).unlink()
        return eid

    monkeypatch.setattr(core, "_run_episode", disrupt)
    assert main(["run", "inspect", *mode]) == 3
    eid, = completed
    out, err = capsys.readouterr()
    assert out == ""
    assert err.startswith(f"cannot report run {eid} (")
    assert err.endswith("). Execution may already have occurred. Check the original store before retrying.\n")
    assert len(err.splitlines()) == 1 and str(tmp_path) not in err
    assert len(calls) == 1


@pytest.mark.parametrize("mode", [["-j"], [], ["--force-rich"], ["-q"]])
@pytest.mark.parametrize("redirect", [True, False])
def test_late_manifest_change_suppresses_output_and_warning(selected, tmp_path, monkeypatch, capsys, mode, redirect):
    from noesis.cli import __main__ as cli

    _, calls, root = selected
    original = cli.read_summary

    def change(directory, *, identity):
        summary = original(directory, identity=identity)
        manifest = directory / "manifest.json"
        manifest.rename(tmp_path / "moved")
        if redirect:
            manifest.symlink_to(tmp_path / "moved")
        return {**summary, "outcome": "future_outcome"}

    monkeypatch.setattr(cli, "read_summary", change)
    assert main(["run", "inspect", *mode]) == 3
    directory, = root.glob("ep_*")
    out, err = capsys.readouterr()
    assert out == "" and err.startswith(f"cannot report run {directory.name} (")
    assert err.count("\n") == 1 and "future_outcome" not in err
    assert len(calls) == 1


def test_output_encoding_failure(selected, capsys):
    from contextlib import redirect_stdout
    import io

    _, calls, root = selected
    stream = io.TextIOWrapper(io.BytesIO(), encoding="ascii")
    with redirect_stdout(stream):
        assert main(["run", "Noēsis"]) == 3
    directory, = root.glob("ep_*")
    assert not stream.buffer.getvalue()
    assert capsys.readouterr().err.startswith(f"cannot report run {directory.name} (")
    assert len(calls) == 1


@pytest.mark.parametrize("status", ["interrupted", "paused"])
def test_only_runner_confirms_partial_result(selected, monkeypatch, capsys, status):
    from dataclasses import replace

    session, calls, root = selected
    session.configure(governance_mode="enforce", governance_pause_on_veto=True)
    original = core.EpisodeRunner.run

    def pause(runner, request):
        result = original(runner, request)
        assert result.pending_checkpoint is not None
        result.outcome = replace(result.outcome, status=status)
        return result

    monkeypatch.setattr(core.EpisodeRunner, "run", pause)
    assert main(["run", "danger", "-j"]) == 1
    out, err = capsys.readouterr()
    result = json.loads(out)
    assert not err and len(calls) == 1
    assert Path(result["episode_dir"]) == root / result["episode_id"]
    assert result["outcome"] is result["adapter_result"] is None
    assert result["artifacts"] == {"state": "state.json", "events": "events.jsonl"}


@pytest.mark.parametrize("policy", ["off", "audit"])
def test_failed_goal_is_not_an_invocation_failure(selected, capsys, policy):
    session, calls, root = selected
    session.configure(governance_mode=policy)
    assert main(["run", "inspect", "--workspace", ".", "--verify-file-exists", "absent", "-j"]) == 1
    out, err = capsys.readouterr()
    result = json.loads(out)
    assert result["outcome"] == "goal_not_achieved"
    assert result["verification"]["passed"] is False
    assert result["adapter_result"] == "success"
    assert not err and len(calls) == 1


def test_same_id_decoy_and_optional_omissions(selected, monkeypatch, capsys, tmp_path):
    _, calls, root = selected
    original = core._run_episode
    before = {}

    def finish(**kwargs):
        eid = original(**kwargs)
        actual = root / eid
        for name in ("events.jsonl", "state.json"):
            (actual / name).unlink()
        for other in [tmp_path / eid, tmp_path / "default/.noesis/episodes" / eid]:
            other.mkdir(parents=True)
            (other / "summary.json").write_text(json.dumps({"episode_id": eid, "outcome": "error"}))
            (other / "events.jsonl").touch()
        before.update({p: p.read_bytes() for p in actual.iterdir() if p.is_file()})
        return eid

    monkeypatch.setattr(core, "_run_episode", finish)
    assert main(["run", "inspect", "-j"]) == 0
    result = json.loads(capsys.readouterr().out)
    actual = root / result["episode_id"]
    assert result["outcome"] == "success_unverified" and result["episode_dir"] == str(actual)
    assert result["artifacts"] == {"summary": "summary.json", "manifest": "manifest.json"}
    assert before == {p: p.read_bytes() for p in actual.iterdir() if p.is_file()}
    assert len(calls) == 1


def test_runner_exception_keeps_its_diagnostic(selected, monkeypatch, capsys):
    def fail(**kwargs):
        raise RuntimeError("runner stopped")

    monkeypatch.setattr(core, "_run_episode", fail)
    assert main(["run", "inspect", "-j"]) == 3
    assert capsys.readouterr() == ("", "runner error: runner stopped\n")


def test_nonfinite_verification_never_emits_invalid_json(selected, monkeypatch, capsys):
    from noesis.cli import __main__ as cli

    original = cli.read_summary

    def invalid(*args, **kwargs):
        summary = original(*args, **kwargs)
        return {**summary, "verification": {"passed": float("nan")}}

    monkeypatch.setattr(cli, "read_summary", invalid)
    assert main(["run", "inspect", "-j"]) == 3
    out, err = capsys.readouterr()
    assert not out and err.startswith("cannot report run ep_")
