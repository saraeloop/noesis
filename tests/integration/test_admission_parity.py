"""Mutation destinations, conflict-only history and externally observed effects."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import shutil
import sys

import pytest

import noesis as ns
from noesis import approvals, core
from noesis.domain.run_lifecycle import (
    CheckpointNotFoundError,
    RunLifecycleError,
    RunSealedError,
)
from noesis.infrastructure import episode_admission, locking
from noesis.infrastructure.layout import FileSystemLayoutResolver
from noesis.runtime.paths import resolve_noesis_paths


def session(store):
    runtime = ns.create_session()
    runtime.configure(
        runs_dir=str(store),
        learn_mode="off",
        planner_mode="minimal",
        governance_mode="enforce",
        governance_pause_on_veto=True,
    )
    return runtime


def inventory(root):
    return {
        p.relative_to(root): (
            p.lstat().st_ino,
            p.readlink() if p.is_symlink() else p.read_bytes() if p.is_file() else None,
        )
        for p in root.rglob("*")
    }


def pause(store):
    runtime = session(store)
    episode = runtime.solve(task="inspect danger", using=unexpected, intuition=False)
    return episode, store / ".noesis/episodes" / episode


def unexpected(task):
    pytest.fail("entered an executor before admission")


@pytest.mark.parametrize("suffix", ["", ".noesis", ".noesis/episodes"])
@pytest.mark.parametrize(
    "case", ["canonical", "duplicate", "member", "excluded", "protected"]
)
def test_physical_membership(tmp_path, suffix, case):
    store = tmp_path / "A/store"
    eid, root = pause(store)
    history, foreign = store / "runs" / eid, store.parent / "runs" / eid
    if case in ("duplicate", "member"):
        shutil.copytree(root, history)
    if case in ("protected", "excluded"):
        shutil.copytree(root, foreign)
    if case in ("member", "excluded"):
        root.rename(tmp_path / "inactive")
    runtime = session(store / suffix)
    expected = {
        "duplicate": RunLifecycleError,
        "protected": RunLifecycleError,
        "excluded": FileNotFoundError,
    }.get(case, CheckpointNotFoundError)
    before = inventory(tmp_path)
    with pytest.raises(expected) as failure:
        runtime.resume_run(eid, checkpoint_id="chk_000000000000", using=unexpected)
    assert type(failure.value) is expected
    assert str(foreign.parent) not in str(failure.value)
    # A unique legacy member may acquire its existing H1 sidecar.
    after = inventory(tmp_path)
    assert all(after[k] == v for k, v in before.items())
    assert all(
        case == "member" and ".noesis-locks" in k.parts
        for k in after.keys() - before.keys()
    )


@pytest.mark.parametrize(
    "operation", ["interrupt", "checkpoint", "resume", "resume_run"]
)
def test_excluded_only_misses_before_probes(tmp_path, monkeypatch, operation):
    store = tmp_path / "A/store"
    foreign = tmp_path / "foreign"
    (foreign / "runs/ep_X").mkdir(parents=True)
    runtime = session(store)
    before = inventory(tmp_path)
    original = Path.stat

    def guard(path, *args, **kwargs):
        assert not path.is_relative_to(foreign / "runs")
        assert not path.is_relative_to(store.parent / "runs")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "stat", guard)
        kwargs = {"checkpoint_id": "chk_none"} if operation.startswith("resume") else {}
        with pytest.raises(FileNotFoundError):
            getattr(runtime, operation)("ep_X", workspace=foreign, **kwargs)
    assert inventory(tmp_path) == before


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("where", ["parent", "workspace", "legacy"])
def test_fresh_collision_before_ensure(tmp_path, monkeypatch, asynchronous, where):
    store = tmp_path / "A/store"
    workspace = tmp_path / "B"
    ids = core._mint_episode_ids(2, None)
    monkeypatch.setattr(core, "_mint_episode_ids", lambda *a: ids)
    conflict = {"parent": store.parent, "workspace": workspace, "legacy": store}[where]
    (conflict / "runs" / ids.episode_id).mkdir(parents=True)
    runtime = session(store / ".noesis/episodes")
    before = inventory(tmp_path)
    with pytest.raises(RunLifecycleError):
        kwargs = dict(
            task="work", using=unexpected, workspace=workspace, intuition=False
        )
        if asynchronous:
            asyncio.run(runtime.solve_async(**kwargs))
        else:
            runtime.solve(**kwargs)
    assert inventory(tmp_path) == before


@pytest.mark.parametrize("change", ["eligible", "protected", "rotation"])
def test_under_lock_rechecks_physical_membership(tmp_path, monkeypatch, change):
    store = tmp_path / "store"
    eid, root = pause(store)
    runtime = session(store / ".noesis/episodes")
    before = inventory(root)

    @contextmanager
    def race(path):
        with locking.try_episode_lock(path) as identity:
            if change == "rotation":
                moved = tmp_path / "previous"
                store.rename(moved)
                (store / ".noesis/episodes").mkdir(parents=True)
                (moved / ".noesis/episodes" / eid).rename(root)
            else:
                ((store if change == "eligible" else tmp_path) / "runs" / eid).mkdir(
                    parents=True
                )
            yield identity

    monkeypatch.setattr(episode_admission, "try_episode_lock", race)
    with pytest.raises(RunLifecycleError) as failure:
        runtime.resume_run(eid, checkpoint_id="chk_none")
    assert type(failure.value) is RunLifecycleError
    assert inventory(root) == before


def test_direct_alias_custom_resolution_and_seal(tmp_path):
    direct = tmp_path / "direct"
    (direct / "episodes").mkdir(parents=True)
    runtime = session(direct)
    eid = runtime.run("one", intuition=False)
    assert not (direct / ".noesis").exists()
    (direct / "episodes" / eid).rename(direct / "episodes/old")
    (direct / "episodes/old").rename(direct / eid)
    with pytest.raises(FileNotFoundError):
        runtime.interrupt(eid)
    calls = []

    class Custom(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append((workspace, runs_dir))
            return resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "custom")

    runtime.with_ports(layout=(Custom(), "layout/1.0"))
    eid = runtime.run("two", intuition=False)
    with pytest.raises(RunSealedError):
        runtime.interrupt(eid)
    assert calls == [(None, direct)] * 2


def test_review_and_grant_stay_in_one_eligible_bundle(tmp_path):
    store = tmp_path / "store"
    target = tmp_path / "journal"
    command = "import os,sys; f=open(sys.argv[-1],'ab',buffering=0); f.write(b'once'); os.fsync(f.fileno())"
    with ns.session_provider().use(session(store)):
        eid = approvals.prepare_subprocess(
            "Write", target=target, argv=[sys.executable, "-I", "-c", command]
        )
        root = Path(ns.paths(eid)["dir"])
        review = approvals.pending_review(eid)
    legacy = store / "runs" / eid
    legacy.parent.mkdir()
    root.rename(legacy)
    with ns.session_provider().use(session(store / ".noesis/episodes")):

        def decide(approved):
            return approvals.record_decision(
                eid,
                review=review,
                approver_id="operator",
                approved=approved,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
            )

        assert approvals.pending_review(eid) == review
        decide(True)
        foreign = tmp_path / "runs" / eid
        shutil.copytree(legacy, foreign)
        before = inventory(tmp_path)
        for approved in [False, True]:
            with pytest.raises(RunLifecycleError):
                decide(approved)
        with pytest.raises(RunLifecycleError):
            ns.resume_run(eid, checkpoint_id=review["checkpoint_id"])
        assert inventory(tmp_path) == before and not target.exists()
        foreign.rename(tmp_path / "inactive")
        ns.resume_run(eid, checkpoint_id=review["checkpoint_id"])
        assert target.read_bytes() == b"once"
        assert json.loads((legacy / "final.json").read_text())["outcome"] == "success"
        assert not root.exists()


@pytest.mark.parametrize("suffix", ["", ".noesis", ".noesis/episodes"])
def test_linked_workspace_retains_parent_conflict(tmp_path, suffix):
    owner = tmp_path / "B/other"
    eid, root = pause(owner)
    store = tmp_path / "A/store"
    store.mkdir(parents=True)
    (store / ".noesis").symlink_to(owner / ".noesis", target_is_directory=True)
    runtime = session(store / suffix)
    with pytest.raises(CheckpointNotFoundError):
        runtime.resume_run(
            eid, checkpoint_id="chk_none", workspace=tmp_path / "elsewhere"
        )
    (store.parent / "runs" / eid).mkdir(parents=True)
    before = inventory(root)
    with pytest.raises(RunLifecycleError) as failure:
        runtime.resume_run(
            eid, checkpoint_id="chk_none", workspace=tmp_path / "elsewhere"
        )
    assert type(failure.value) is RunLifecycleError
    assert inventory(root) == before


@pytest.mark.parametrize("bad", [None, PermissionError("custom")])
def test_custom_failure_never_falls_back(tmp_path, bad):
    store = tmp_path / "store"
    runtime = session(store)
    calls = []

    class Override(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            calls.append((workspace, runs_dir))
            if bad:
                raise bad
            return None

    runtime.with_ports(layout=(Override(), "layout/1.0"))
    before = inventory(tmp_path)
    with pytest.raises(PermissionError if bad else RunLifecycleError):
        runtime.run("test", intuition=False)
    assert calls == [(None, store)] and inventory(tmp_path) == before


@pytest.mark.skipif(sys.platform == "win32", reason="cannot rename open file")
def test_replaced_locked_sidecar(tmp_path, monkeypatch):
    store = tmp_path / "store"
    eid, root = pause(store)
    before = inventory(root)

    @contextmanager
    def race(path):
        with locking.try_episode_lock(path) as original:
            path.rename(path.with_suffix(".old"))
            with locking.try_episode_lock(path):
                yield original

    monkeypatch.setattr(episode_admission, "try_episode_lock", race)
    with pytest.raises(RunLifecycleError, match="changed"):
        session(store).resume_run(eid, checkpoint_id="chk_none")
    assert inventory(root) == before


def test_custom_legacy_inside_evidence_is_unsafe(tmp_path):
    from dataclasses import replace

    parent = tmp_path / "outside/.noesis/episodes/ep_parent"
    (parent / "ep_X").mkdir(parents=True)
    (parent / "events.jsonl").touch()
    (parent / "final.json").touch()
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path / "primary")

    class Custom(FileSystemLayoutResolver):
        def resolve(self, *, workspace, runs_dir):
            return replace(layout, legacy_episode_dirs=(parent,))

    runtime = session(tmp_path / "store")
    runtime.with_ports(layout=(Custom(), "layout/1.0"))
    before = inventory(tmp_path)
    with pytest.raises(RunLifecycleError, match="inside episode evidence"):
        runtime.interrupt("ep_X")
    assert inventory(tmp_path) == before


def test_linked_primary_keeps_full_process_history(tmp_path):
    from noesis.infrastructure.episode_admission import EpisodeStorage

    store, physical = tmp_path / "A/store", tmp_path / "B/other"
    store.mkdir(parents=True)
    (physical / "episodes/processes").mkdir(parents=True)
    (physical.parent / "processes").mkdir()
    (store / ".noesis").symlink_to(physical, target_is_directory=True)
    expected = resolve_noesis_paths(workspace=None, runs_dir=store)
    storage = EpisodeStorage.bind(FileSystemLayoutResolver(), store, None)
    actual = storage.execution_layout(storage.members())
    assert len(expected.legacy_process_dirs) == 2
    assert actual.legacy_process_dirs == expected.legacy_process_dirs


def test_linked_store_parent_remains_protected_with_workspace(tmp_path):
    store, alias = tmp_path / "owner/store", tmp_path / "A/link"
    eid, _ = pause(store)
    alias.parent.mkdir()
    alias.symlink_to(store, target_is_directory=True)
    (alias.parent / "runs" / eid).mkdir(parents=True)
    with pytest.raises(RunLifecycleError) as failure:
        session(alias).resume_run(
            eid, checkpoint_id="chk_none", workspace=tmp_path / "separate"
        )
    assert type(failure.value) is RunLifecycleError


def test_linked_layout_cannot_reallocate_reserved_generation(tmp_path):
    from noesis.domain.process import Process, derive_process_identity

    store, owner = tmp_path / "A/store", tmp_path / "B/other"
    store.mkdir(parents=True)
    (owner / "episodes").mkdir(parents=True)
    (store / ".noesis").symlink_to(owner, target_is_directory=True)
    pid = derive_process_identity(
        workspace_identity=str(store.parent), process_name="retained"
    ).process_id
    record = owner.parent / "processes" / f"{pid}.json"
    record.parent.mkdir()
    stored = json.dumps(
        Process(pid, "retained", run_index=3, next_run_index=12).to_dict()
    )
    record.write_text(stored)
    with pytest.raises(ValueError, match="legacy"):
        session(store).run("one", process="retained", intuition=False)
    assert (
        record.read_text() == stored
        and not (owner / "processes" / record.name).exists()
    )


@pytest.mark.parametrize(
    "location", ["", "runs", ".noesis/runs", ".noesis/episodes/runs"]
)
def test_legacy_members_and_proved_alias_share_one_lock(tmp_path, location):
    store = tmp_path / "store"
    eid, root = pause(store)
    dest = store / location / eid
    dest.parent.mkdir(parents=True, exist_ok=True)
    root.rename(dest)
    if location == ".noesis/runs":
        (store / "runs").symlink_to(".noesis/runs", target_is_directory=True)
    (tmp_path / "runs").symlink_to(dest.parent, target_is_directory=True)
    before = inventory(dest)
    with locking.try_episode_lock(episode_admission._lock_path(dest)):
        for spelling in [store, store / ".noesis", root.parent]:
            with pytest.raises(RunLifecycleError, match="busy"):
                session(spelling).resume_run(eid, checkpoint_id="chk_none")
    for spelling in [store, store / ".noesis", root.parent]:
        with pytest.raises(CheckpointNotFoundError):
            session(spelling).resume_run(eid, checkpoint_id="chk_none")
    assert inventory(dest) == before


@pytest.mark.parametrize(
    "fault", ["file", "dangling", "cycle", "foreign", "nested", "link-prefix"]
)
def test_invalid_walk_never_initializes_store(tmp_path, fault):
    store = tmp_path / "store"
    store.mkdir()
    anchor = tmp_path / "anchor"
    source = anchor / ".." / "store"
    if fault == "file":
        anchor.touch()
    elif fault == "dangling":
        anchor.symlink_to("missing", target_is_directory=True)
    elif fault == "cycle":
        anchor.symlink_to(anchor, target_is_directory=True)
    elif fault == "foreign":
        source = store
        (store / "runs").symlink_to(tmp_path, target_is_directory=True)
    elif fault == "link-prefix":
        (store / "file").touch()
        anchor.symlink_to(store / "file/..", target_is_directory=True)
    else:
        source = store / ".noesis/work/.noesis"
    runtime = session(source)
    before = inventory(tmp_path)
    with pytest.raises((RunLifecycleError, OSError)):
        runtime.run("test", intuition=False)
    assert not (store / ".noesis").exists()
    assert inventory(tmp_path) == before


def test_configured_walk_and_native_suffix_alias(tmp_path):
    store = tmp_path / "physical/store"
    (store.parent / "anchor").mkdir(parents=True)
    (tmp_path / "link").symlink_to(store.parent / "anchor", target_is_directory=True)
    for prefix in [tmp_path / "link/..", store.parent / "absent/.."]:
        eid = session(prefix / "store").run("test", intuition=False)
        assert (store / ".noesis/episodes" / eid / "final.json").exists()
    assert not (tmp_path / "store").exists()
    alias = store / ".NOESIS/EPISODES"
    if alias.exists() and alias.samefile(store / ".noesis/episodes"):
        before = inventory(store)
        try:
            eid = session(alias).run("test", intuition=False)
        except RunLifecycleError:
            assert inventory(store) == before
        else:
            assert (alias / eid / "final.json").exists()
        assert not (alias / ".noesis").exists()


def test_excluded_guard_access_failure_is_private(tmp_path, monkeypatch):
    store = tmp_path / "store"
    eid, root = pause(store)
    foreign = tmp_path / "runs"
    foreign.mkdir()
    before = inventory(tmp_path)
    original = Path.stat
    seen = []

    def deny(path, *args, **kwargs):
        if path.is_relative_to(foreign):
            seen.append(path)
            if path != foreign:
                raise PermissionError(str(path))
        return original(path, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "stat", deny)
        with pytest.raises(RunLifecycleError) as exc:
            session(root.parent).resume_run(eid, checkpoint_id="chk_none")
    assert foreign / eid in seen
    assert set(seen) <= {foreign, foreign / eid}
    assert str(foreign) not in str(exc.value)
    assert inventory(tmp_path) == before


@pytest.mark.parametrize("suffix", ["", ".noesis", ".noesis/episodes"])
def test_composed_links_keep_intermediate_parent_protection(tmp_path, suffix):
    alias = tmp_path / "A/link"
    intermediate = tmp_path / "B/store"
    owner = tmp_path / "C/dest"
    eid, root = pause(owner)
    alias.parent.mkdir()
    intermediate.mkdir(parents=True)
    alias.symlink_to(intermediate, target_is_directory=True)
    (intermediate / ".noesis").symlink_to(owner / ".noesis", target_is_directory=True)
    runtime = session(alias / suffix)
    with pytest.raises(CheckpointNotFoundError):
        runtime.resume_run(eid, checkpoint_id="chk_none", workspace=tmp_path / "other")
    (intermediate.parent / "runs" / eid).mkdir(parents=True)
    before = inventory(root)
    with pytest.raises(RunLifecycleError) as refusal:
        runtime.resume_run(eid, checkpoint_id="chk_none", workspace=tmp_path / "other")
    assert type(refusal.value) is RunLifecycleError
    assert inventory(root) == before


@pytest.mark.parametrize("suffix", ["", ".noesis", "direct"])
def test_link_to_direct_store_keeps_direct_conflicts(tmp_path, suffix):
    store, direct = tmp_path / "A/store", tmp_path / "B/other"
    store.mkdir(parents=True)
    (direct / "episodes/ep_X").mkdir(parents=True)
    (store / ".noesis").symlink_to(direct, target_is_directory=True)
    (direct.parent / ".noesis/runs/ep_X").mkdir(parents=True)
    runtime = session(direct if suffix == "direct" else store / suffix)
    before = inventory(tmp_path)
    with pytest.raises(RunLifecycleError, match="ambiguous"):
        runtime.interrupt("ep_X")
    assert inventory(tmp_path) == before
