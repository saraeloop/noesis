"""Read selection against isolated stores, including the installed Python package."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sys

import pytest

import noesis as ns
from noesis import approvals
from noesis.infrastructure.layout import FileSystemLayoutResolver
from noesis.runtime.paths import resolve_noesis_paths

ID = "ep_same"


def session(store):
    s = ns.create_session()
    s.configure(runs_dir=str(store), learn_mode="off", planner_mode="minimal")
    return s


def write(root, label, eid=ID):
    directory = root / eid
    directory.mkdir(parents=True)
    (directory / "summary.json").write_text(
        json.dumps({"episode_id": eid, "task": label})
    )
    (directory / "events.jsonl").write_text(json.dumps({"task": label}) + "\n")
    return directory


def check(label, directory, **kw):
    assert Path(ns.paths(ID, **kw)["dir"]) == directory
    assert ns.summary.read(ID, **kw)["task"] == label
    assert list(ns.events.read(ID, **kw)) == [{"task": label}]
    assert [row["task"] for row in ns.list_runs(**kw)] == [label]
    assert ns.last(**kw) == ID


def test_scopes_and_stream_bind_when_called(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    stores = {label: session(Path(label)) for label in "ABC"}
    dirs = {
        label: write(tmp_path / label / ".noesis/episodes", label) for label in stores
    }
    with ns.session_provider().use(stores["A"]):
        with ns.session_provider().use(stores["B"]):
            check("B", dirs["B"])
            check("C", dirs["C"], context=stores["C"].context)
            stream = ns.events.read(ID, stream=True)
        check("A", dirs["A"])
    stores["B"].configure(runs_dir=str(tmp_path / "C"))
    monkeypatch.chdir(tmp_path.parent)
    (dirs["B"] / "events.jsonl").write_text('{"task":"later"}\n')
    assert list(stream) == [{"task": "later"}]


def test_task_local_sessions(tmp_path):
    async def run(label):
        store = tmp_path / label
        root = write(store / ".noesis/episodes", label)
        with ns.session_provider().use(session(store)):
            await asyncio.sleep(0)
            check(label, root)

    async def main():
        await asyncio.gather(run("first"), run("second"))

    asyncio.run(main())


@pytest.mark.parametrize("suffix", ["", ".noesis", ".noesis/episodes"])
def test_only_store_members_from_first_lookup(tmp_path, monkeypatch, suffix):
    store = tmp_path / "store"
    c = store / ".noesis"
    e = c / "episodes"
    for name, root in zip("abcde", (e, store, store / "runs", c / "runs", e / "runs")):
        write(root, name, "ep_" + name)
    foreign = tmp_path / "runs"
    write(foreign, "excluded")
    unrelated = store / "unrelated"
    unrelated.mkdir()
    ctx = session(store / suffix).context
    stat = Path.stat

    def guard(path, *args, **kwargs):
        assert not path.is_relative_to(foreign) and path != unrelated, path
        return stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guard)
    assert {r["task"] for r in ns.list_runs(context=ctx)} == set("abcde")
    for name in "abcde":
        assert ns.summary.read("ep_" + name, context=ctx)["task"] == name
    assert ns.summary.read(ID, context=ctx) == {}
    assert list(ns.events.read(ID, context=ctx, stream=True)) == []
    assert Path(ns.paths(ID, context=ctx)["dir"]) == e / ID


def test_direct_and_explicit_flat(tmp_path):
    store = tmp_path / "direct"
    (store / "episodes").mkdir(parents=True)
    write(store, "foreign")
    chosen = write(store / "runs", "direct")
    check("direct", chosen, context=session(store).context)
    other = write(tmp_path / "runs", "flat")
    check("flat", other, context=session(tmp_path / "runs").context)


def test_shadow_before_summary_and_legacy_ambiguity(tmp_path):
    store = tmp_path / "store"
    write(store, "first")
    write(store / "runs", "second")
    canonical = store / ".noesis/episodes" / ID
    canonical.mkdir(parents=True)
    ctx = session(store).context
    assert ns.list_runs(context=ctx) == []
    assert ns.last(context=ctx) is None
    assert ns.summary.read(ID, context=ctx) == {}
    canonical.rmdir()
    for op in (ns.paths, ns.summary.read, ns.events.read):
        with pytest.raises(OSError, match="ambiguous"):
            op(ID, context=ctx)
    for op in (ns.list_runs, ns.last):
        with pytest.raises(OSError, match="ambiguous"):
            op(context=ctx)


def test_redirect_replacement_and_provider_failure(tmp_path):
    s = session(tmp_path / "nominal")
    write(tmp_path / "nominal/.noesis/episodes", "old")
    check("old", tmp_path / "nominal/.noesis/episodes" / ID, context=s.context)
    dest = resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "redirect")
    trusted = tmp_path / "trusted"
    directory = write(trusted, "new")
    calls = []

    class Redirect(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append((workspace, runs_dir))
            return replace(dest, legacy_episode_dirs=(trusted,))

        def ensure(self, layout):
            pytest.fail("reader initialized storage")

    s.with_ports(layout=(Redirect(), "layout/1.0"))
    check("new", directory, context=s.context)
    stream = ns.events.read(ID, context=s.context, stream=True)
    assert calls == [(None, tmp_path / "nominal")] * 6

    class Denied(Redirect):
        def resolve(self, **kw):
            raise PermissionError("denied")

    s.with_ports(layout=(Denied(), "layout/1.0"))
    assert list(stream) == [{"task": "new"}]
    with pytest.raises(PermissionError):
        ns.list_runs(context=s.context)
    assert not dest.root.exists()


def test_missing_store_remains_absent(tmp_path):
    path = tmp_path / "absent"
    ctx = session(path).context
    assert ns.summary.read("unknown", context=ctx) == {}
    assert list(ns.events.read("unknown", context=ctx)) == []
    assert ns.last(context=ctx) is None
    assert not path.exists()


def test_pending_review_binds_before_reading_events(tmp_path, monkeypatch):
    store = tmp_path / "store"
    s = session(store)
    s.configure(governance_mode="enforce")
    with ns.session_provider().use(s):
        eid = approvals.prepare_subprocess(
            "mock", argv=[sys.executable, "-V"], target=tmp_path / "out"
        )
        root = Path(ns.paths(eid)["dir"])
        original = approvals.pending_review(eid)
        legacy = store / "runs" / eid
        legacy.parent.mkdir()
        root.rename(legacy)
        read = approvals.read_events

        def change(directory):
            assert directory == legacy
            result = read(directory)
            root.mkdir()
            return result

        monkeypatch.setattr(approvals, "read_events", change)
        assert approvals.pending_review(eid) == original
        with pytest.raises(RuntimeError, match="ambiguous"):
            approvals.record_decision(
                eid, review=original, approver_id="reviewer", approved=False
            )
    assert not (tmp_path / "out").exists()


def test_live_instance_override_wins(tmp_path, monkeypatch):
    ctx = session(tmp_path / "original").context
    assert ns.summary.read(ID, context=ctx) == {}
    dest = resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "redirect")
    write(dest.episodes_dir, "redirect")
    calls = []

    def redirect(*, workspace, runs_dir):
        calls.append((workspace, runs_dir))
        return dest

    monkeypatch.setattr(ctx.require("layout", "layout/1.0"), "resolve", redirect)
    assert ns.summary.read(ID, context=ctx)["task"] == "redirect"
    assert calls == [(None, tmp_path / "original")]


def test_parent_components_validate_physical_prefix(tmp_path):
    store = tmp_path / "target/store"
    root = write(store / "runs", "history")
    (store / "child").mkdir()
    (store / "ep_notes.txt").touch()
    (tmp_path / "link").symlink_to(store / "child", target_is_directory=True)
    (tmp_path / "broken").symlink_to(store / "absent", target_is_directory=True)
    for spelling in (store / "missing/..", tmp_path / "link/.."):
        check("history", root, context=session(spelling).context)
    for spelling in (store / "ep_notes.txt/..", tmp_path / "broken/.."):
        with pytest.raises(OSError):
            ns.list_runs(context=session(spelling).context)


def test_native_aliases_and_eligible_root_links(tmp_path):
    store = tmp_path / "store"
    history = write(store / ".noesis/runs", "history")
    (store / ".noesis/episodes").mkdir()
    (store / "runs").symlink_to(".noesis/runs", target_is_directory=True)
    check("history", history, context=session(store).context)
    alias = store / ".NOESIS/EPISODES"
    if alias.exists() and alias.samefile(store / ".noesis/episodes"):
        ctx = session(alias).context
        check("history", history, context=ctx)
        assert Path(ns.paths(ID.upper(), context=ctx)["dir"]) == history
    else:
        assert ns.summary.read(ID.upper(), context=session(store).context) == {}


@pytest.mark.parametrize("name", ["episodes", ".noesis"])
def test_dangling_classifier_cannot_select_alternate_history(tmp_path, name):
    store = tmp_path / "store"
    write(store if name == "episodes" else store / "episodes", "alternate")
    (store / name).symlink_to(tmp_path / "missing", target_is_directory=True)
    with pytest.raises(OSError):
        ns.summary.read(ID, context=session(store).context)


@pytest.mark.parametrize("case", ["direct", "chain", "intermediate", "unknown"])
def test_no_foreign_probe_through_links(tmp_path, monkeypatch, case):
    store = tmp_path / "store"
    ctx = session(store).context
    foreign = tmp_path / "foreign"
    write(foreign, "outside")
    store.mkdir()
    if case == "direct":
        link = store / "episodes"
    else:
        (store / ".noesis/episodes").mkdir(parents=True)
        if case == "chain":
            (store / "runs").symlink_to(".noesis/runs", target_is_directory=True)
            link = store / ".noesis/runs"
        elif case == "intermediate":
            (store / "runs").symlink_to(
                "alias/../.noesis/runs", target_is_directory=True
            )
            link = store / "alias"
        else:
            link = store / ".noesis/episodes/ordinary"
    link.symlink_to(foreign, target_is_directory=True)
    original = Path.stat

    def guard(path, *args, **kwargs):
        assert not path.is_relative_to(foreign)
        assert link not in path.parents
        assert path != link or not kwargs.get("follow_symlinks", True)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guard)
    if case == "unknown":
        assert Path(ns.paths("ordinary", context=ctx)["dir"]) == link
    else:
        with pytest.raises(OSError):
            ns.paths(ID, context=ctx)


@pytest.mark.parametrize("replacement", ["directory", "link", "ancestor"])
def test_stream_rejects_retargeting(tmp_path, replacement):
    store = tmp_path / "store"
    source = write(store / ".noesis/episodes", "original")
    other = write(tmp_path / "foreign", "replacement")
    stream = ns.events.read(ID, stream=True, context=session(store).context)
    if replacement == "ancestor":
        source.parent.rename(store / "old")
        source.parent.symlink_to(other.parent, target_is_directory=True)
    else:
        source.rename(store / "old")
        if replacement == "link":
            source.symlink_to(other, target_is_directory=True)
        else:
            shutil.copytree(other, source)
    with pytest.raises(OSError):
        list(stream)


def test_integrity_failures_do_not_fall_back(tmp_path):
    ctx = session(tmp_path).context
    write(tmp_path / "runs", "good")
    directory = write(tmp_path / ".noesis/episodes", "canonical")
    summary = directory / "summary.json"
    summary.write_text('{"manifest":{"path":"../outside"}}')
    with pytest.raises(ValueError):
        ns.list_runs(context=ctx, strict_manifest=True)
    summary.unlink()
    summary.symlink_to(tmp_path / "runs" / ID / "summary.json")
    with pytest.raises(OSError):
        ns.summary.read(ID, context=ctx)
    with pytest.raises(ValueError):
        ns.paths("../ep_same", context=ctx)


def test_invalid_component_inside_configured_link(tmp_path):
    store = tmp_path / "store"
    write(store / "runs", "history")
    (store / "file").touch()
    link = tmp_path / "alias"
    link.symlink_to(store / "file/..", target_is_directory=True)
    with pytest.raises(OSError):
        ns.summary.read(ID, context=session(link).context)


def test_retained_listing_identity_checked_before_detail(tmp_path, monkeypatch):
    from noesis.io import _check_artifact, _episode_layout, _listed_runs

    source = write(tmp_path / ".noesis/episodes", "original")
    layout = _episode_layout(session(tmp_path).context)
    [(root, identity, row)] = _listed_runs(layout)
    assert row["task"] == "original"
    source.rename(tmp_path / "old")
    write(source.parent, "replacement")
    original = Path.stat

    def guard(path, *args, **kwargs):
        assert source not in path.parents
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", guard)
    with pytest.raises(OSError, match="changed"):
        _check_artifact(root, "events.jsonl", identity=identity)
