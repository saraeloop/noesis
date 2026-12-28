"""ST-02. Selection belongs to the shared reader, never the renderer."""
from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

import noesis as ns
from noesis.cli.main import main
from noesis.infrastructure.layout import FileSystemLayoutResolver
from noesis.runtime.paths import resolve_noesis_paths


ID = "ep_same"


def bundle(root: Path, task: str) -> Path:
    directory = root / ID
    directory.mkdir(parents=True)
    summary = {"episode_id": ID, "task": task, "process": {"id": "proc"}}
    event = {"episode_id": ID, "phase": "insight", "payload": {"message": task}}
    (directory / "summary.json").write_text(json.dumps(summary))
    (directory / "events.jsonl").write_text(json.dumps(event) + "\n")
    (directory / "manifest.json").write_text(json.dumps({"episode_id": ID, "files": []}))
    return directory


@pytest.fixture
def scoped(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path / "store"))
    with ns.session_provider().use(session):
        yield session


@pytest.mark.parametrize("command", [["view"], ["artifacts", "verify"]])
def test_id_precedes_cwd_and_explicit_operands_stay_direct(scoped, tmp_path, capsys, command):
    stored = bundle(tmp_path / "store/runs", "stored")
    local = bundle(tmp_path, "cwd")
    key = "episode_dir" if command == ["view"] else "manifest_path"

    def selected(target):
        assert main([*command, target, "--json"]) == 0
        path = Path(json.loads(capsys.readouterr().out)[key]).absolute()
        return path if key == "episode_dir" else path.parent

    assert selected(ID) == stored
    assert selected("./" + ID) == local
    assert selected(str(local)) == local
    assert selected(str(local / "manifest.json")) == local
    local.rename(tmp_path / "moved")
    local.write_text("not an episode")
    assert selected(ID) == stored


@pytest.mark.parametrize("args", [
    ["view", ID, "-j"], ["events", ID, "--envelope"], ["events", ID],
    ["insight", ID, "-j"], ["show", ID, "-j"], ["explain", ID, "-j"],
    ["artifacts", "verify", ID, "-j"], ["list", "-j"], ["ps", "-j"],
    ["runs", "--process", "proc", "-j"], ["--full"],
])
def test_custom_binding_once(scoped, tmp_path, capsys, args):
    destination = resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "redirect")
    bundle(tmp_path / "trusted", "selected")
    bundle(tmp_path / "store/runs", "wrong")
    calls = []

    class Redirect(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append((workspace, runs_dir))
            return replace(destination, legacy_episode_dirs=(tmp_path / "trusted",))

    scoped.with_ports(layout=(Redirect(), "layout/1.0"))
    assert main(args) == 0
    output = capsys.readouterr().out
    assert calls == [(None, tmp_path / "store")]
    assert "wrong" not in output
    if "-j" in args or "--envelope" in args:
        assert ("trusted" if args[0] == "artifacts" else "selected") in output


def test_incomplete_canonical_shadows_legacy(scoped, tmp_path, capsys):
    bundle(tmp_path / "store/runs", "legacy")
    current = bundle(tmp_path / "store/.noesis/episodes", "partial")
    (current / "summary.json").unlink()
    for args in (["view", ID], ["show", ID], ["explain", ID], ["ps"], ["list"]):
        assert main([*args, "-j"]) == 0
        output = capsys.readouterr().out
        assert "legacy" not in output
        if args == ["list"]:
            assert json.loads(output) == []
    assert main(["events", ID, "--phase", "plan", "--envelope"]) == 0
    assert json.loads(capsys.readouterr().out)["events"] == []


def test_distinct_legacy_copies_fail_explicitly(scoped, tmp_path, capsys):
    bundle(tmp_path / "store/runs", "first")
    bundle(tmp_path / "store/.noesis/runs", "second")
    for args in (["view", ID], ["show", ID], ["events", ID], ["explain", ID], ["ps"], ["list"]):
        assert main([*args, "-j"]) == 1
        out, err = capsys.readouterr()
        assert "ambiguous" in (out + err).lower()


@pytest.mark.parametrize("args", [
    ["view", ID, "-j"], ["show", ID, "-j"], ["list", "-j"], ["ps", "-j"],
    ["events", ID, "--envelope"], ["explain", ID, "-j"], ["artifacts", "verify", ID, "-j"],
])
def test_explicit_port_beats_scope_and_captures_config_once(scoped, tmp_path, monkeypatch, capsys, args):
    explicit = ns.create_session()
    snapshot = explicit.configure(runs_dir=str(tmp_path / "explicit")).snapshot
    bundle(tmp_path / "explicit/runs", "explicit")
    bundle(tmp_path / "store/runs", "scoped")
    calls = []

    class Config:
        def get(self):
            calls.append("get")
            return snapshot

    explicit.context.register("config", Config(), api=explicit.context.list_ports()["config"])

    def load(specs):
        assert specs == ["config=selected"]
        return explicit.context

    monkeypatch.setattr("noesis.cli.context.load_runtime_context", load)
    assert main(["--port", "config=selected", *args]) == 0
    assert calls == ["get"]
    assert "explicit" in capsys.readouterr().out


def test_no_cwd_or_excluded_parent_probes_and_no_second_lookup(scoped, tmp_path, monkeypatch, capsys):
    bundle(tmp_path, "cwd")
    bundle(tmp_path / "runs", "excluded")
    calls = []
    stat = Path.stat

    def checked(path, *args, **kwargs):
        absolute = path.absolute()
        assert absolute != tmp_path / ID
        assert not absolute.is_relative_to(tmp_path / "runs")
        return stat(path, *args, **kwargs)

    class Empty(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append(runs_dir)
            return layout

    for target in (ID, "ep_absent"):
        with monkeypatch.context() as patch:
            patch.setattr(Path, "stat", checked)
            assert main(["view", target, "-j"]) == 0
        assert json.loads(capsys.readouterr().out)["episode_dir"] is None

    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "empty")
    scoped.with_ports(layout=(Empty(), "layout/1.0"))
    assert main(["view", "./ep_absent", "-j"]) == 0
    assert calls == []
    assert main(["view", ID, "-j"]) == 0
    assert len(calls) == 1


def test_compatibility_view_and_artifact_paths(scoped, tmp_path):
    from argparse import Namespace
    from unittest.mock import Mock

    from noesis.cli.commands.view import COMMAND
    from noesis.cli.context import GlobalOptions, build_context
    from noesis.cli.viewer import load_episode_view

    stored = bundle(tmp_path / "store/runs", "selected")
    local = bundle(tmp_path, "cwd")
    for operand, root in [(ID, stored), ("./" + ID, local)]:
        ctx = build_context(GlobalOptions(), [])
        renderer = Mock()
        args = Namespace(target=operand, open=True, json=True, limit=50, fail_on_invalid=False)
        assert COMMAND.run(args, ctx, renderer) == 0
        assert renderer.json.call_args.args[0]["header"]["task"] == ("selected" if root == stored else "cwd")
        view = load_episode_view(operand, ns=ns, runtime_context=ctx.runtime_context)
        assert Path(view.paths["dir"]).absolute() == root
        if operand == ID:
            assert view.paths == ns.paths(ID)


def test_browser_retains_source_and_rejects_replacement(scoped, tmp_path):
    from noesis.cli.context import GlobalOptions, build_context
    from noesis.cli.tui.browse import BrowseApp

    source = bundle(tmp_path / "store/runs", "listed")
    rows = build_context(GlobalOptions(), []).listed_runs(10)
    app = BrowseApp(episodes=rows)
    app._load_episodes()
    row, = app._episodes
    bundle(tmp_path / "store/.noesis/episodes", "newer")
    events, _ = app._load_episode_artifacts(row)
    assert [event.summary for event in events] == ["listed"]
    source.rename(tmp_path / "moved")
    bundle(tmp_path / "store/runs", "replacement")
    assert app._load_episode_artifacts(row) == ([], None)
    delayed = BrowseApp(episodes=rows)
    delayed._load_episodes()
    assert delayed._load_episode_artifacts(delayed._episodes[0]) == ([], None)


def test_terminal_and_home_reread_original_source(scoped, tmp_path, demo_run):
    from shutil import copytree

    from noesis.cli.__main__ import _fetch_last_episode_info, _fetch_recent_episodes
    from noesis.cli.context import GlobalOptions, build_context
    from noesis.cli.terminal import display_row

    eid = json.loads((demo_run / "summary.json").read_text())["episode_id"]
    directory = copytree(demo_run, tmp_path / "store/runs" / eid)
    ctx = build_context(GlobalOptions(), [])
    recent = _fetch_recent_episodes(ctx)
    (root, identity, row), = ctx.listed_runs(1)
    assert root == directory
    (tmp_path / "store/.noesis/episodes" / eid).mkdir(parents=True)
    assert display_row(root, identity, row)["status"] == "vetoed"
    assert _fetch_last_episode_info(recent).rule_id == "rules.veto.danger"
    directory.rename(tmp_path / "old")
    copytree(demo_run, directory)
    assert display_row(root, identity, row)["status"] == "error"
    assert _fetch_last_episode_info(recent).rule_id is None


def test_inventory_and_episode_artifacts_cannot_redirect(scoped, tmp_path, capsys):
    root = bundle(tmp_path / "store/runs", "selected")
    other = bundle(tmp_path, "other")
    (root / "events.jsonl").unlink()
    (root / "events.jsonl").symlink_to(other / "events.jsonl")
    assert main(["view", ID, "-j"]) == 1
    assert "unsafe" in capsys.readouterr().out
    for entry in ["events.jsonl", "../other", str(other / "events.jsonl")]:
        inventory = {"episode_id": ID, "files": [{"name": entry, "sha256": "abc", "size_bytes": 1}]}
        (root / "manifest.json").write_text(json.dumps(inventory))
        assert main(["artifacts", "verify", ID, "-j"]) == 2
        assert json.loads(capsys.readouterr().out)["issues"][0]["kind"] == "invalid"


def test_injected_readers_before_cli_import_and_after_restore(tmp_path):
    import subprocess
    import sys

    script = """
import noesis as ns

original = ns.summary.read, ns.events.read
ns.summary.read = lambda eid, context: {"episode_id": eid, "task": "remote"}
ns.events.read = lambda eid, context: [{"phase": "start", "episode_id": eid}]
from noesis.cli.query import remote_summary, remote_events

class NoLookup:
    def require(self, *args):
        raise AssertionError("second lookup")
    config_port = None

ctx = NoLookup()
assert remote_summary(ns, ctx, "ep_remote")["task"] == "remote"
assert list(remote_events(ns, ctx, "ep_remote"))[0]["phase"] == "start"
ns.summary.read, ns.events.read = original
assert remote_summary(ns, ctx, "ep_missing") == {}
assert list(remote_events(ns, ctx, "ep_missing")) == []
"""
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, check=True)


def test_explain_validates_stored_spelling_but_reports_operand(scoped, tmp_path, demo_run, monkeypatch, capsys):
    from shutil import copytree

    stored = json.loads((demo_run / "summary.json").read_text())["episode_id"]
    root = copytree(demo_run, tmp_path / "store/runs" / stored)
    # Simulate the physical result on a case-insensitive volume.
    monkeypatch.setattr("noesis.cli.commands.explain._episode_dir", lambda operand, layout: root)
    assert main(["explain", stored.upper(), "-j"]) == 0
    explanation = json.loads(capsys.readouterr().out)
    assert explanation["status"] == "vetoed"
    assert explanation["episode_id"] == stored.upper()


def test_explicit_aliased_parent_retains_path_and_never_queries_the_store(scoped, tmp_path, capsys):
    local = bundle(tmp_path / "physical", "local")
    alias = tmp_path / "alias"
    alias.symlink_to(local.parent, target_is_directory=True)

    class Unavailable(FileSystemLayoutResolver):
        def resolve(self, **kwargs):
            pytest.fail("direct operand attempted store resolution")

    scoped.with_ports(layout=(Unavailable(), "layout/1.0"))
    for path in [alias / ID, alias / ID / "manifest.json"]:
        assert main(["view", str(path), "-j"]) == 0
        output = json.loads(capsys.readouterr().out)
        assert output["episode_dir"] == str(alias / ID)
        assert output["dashboard"]["header"]["task"] == "local"
        assert main(["artifacts", "verify", str(path), "-j"]) == 0
        assert json.loads(capsys.readouterr().out)["manifest_path"] == str(alias / ID / "manifest.json")
