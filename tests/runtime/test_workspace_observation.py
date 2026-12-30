"""Incomplete observation cannot establish that a workspace was unchanged."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest

import noesis as ns
from noesis.cli.terminal import summary_issues
from noesis.domain.artifacts.immutability import ImmutabilityError
from noesis.domain.snapshot import SnapshotCaptureError
from noesis.infrastructure.immutability import FinalizationSealStatus
from noesis.infrastructure.snapshot import FileSystemSnapshotGateway, FileSystemSnapshotMetadataStore, UtcSnapshotClock
from noesis.runtime.artifacts.verify import ManifestVerifier
from noesis.usecases.immutability import ArtifactImmutabilityGuard
from noesis.usecases.snapshot_artifacts import SnapshotArtifactWriter


def deny_scan(monkeypatch, directory):
    scandir = os.scandir

    def scan(path):
        if isinstance(path, (str, Path)) and Path(path) == directory:
            raise PermissionError("unreadable directory")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", scan)


@pytest.mark.parametrize("case", ["missing", "file", "root", "subtree", "ignored"])
def test_gateway_never_returns_partial_inventory(tmp_path, case, monkeypatch):
    root = tmp_path / "workspace"
    if case == "file":
        root.touch()
    elif case != "missing":
        root.mkdir()
        (root / "visible").touch()
        child = root / (".git" if case == "ignored" else "private")
        child.mkdir()
        deny_scan(monkeypatch, root if case == "root" else child)
    if case == "ignored":
        assert list(FileSystemSnapshotGateway().capture(root).files) == ["visible"]
    else:
        with pytest.raises(SnapshotCaptureError) as exc:
            FileSystemSnapshotGateway().capture(root)
        assert isinstance(exc.value.__cause__, OSError)


@pytest.fixture(params=["sync", "async"])
def solve(request, tmp_path):
    store = tmp_path / "store"
    session = ns.create_session()
    session.configure(runs_dir=str(store), learn_home=str(tmp_path / "learn"),
                      learn_mode="off", planner_mode="minimal", governance_mode="off")
    journal = tmp_path / "journal"

    def run(workspace, verify, effect=lambda: None, *, calls):
        class Graph:
            def invoke(self, payload):
                with journal.open("a") as out:
                    out.write("entered\n")
                effect()
                return payload

        kwargs = dict(task="Inspect workspace", using=Graph(), workspace=workspace,
                      verify=verify, intuition=False)
        if request.param == "sync":
            eid = session.solve(**kwargs)
        else:
            eid = asyncio.run(session.solve_async(**kwargs))
        assert (journal.read_text() if journal.exists() else "") == "entered\n" * calls
        ep = store / ".noesis" / "episodes" / eid
        assert ManifestVerifier(strict=True).verify_path(ep / "manifest.json").status == "ok"
        summary = json.loads((ep / "summary.json").read_text())
        assert not summary_issues(summary)
        final = json.loads((ep / "final.json").read_text())
        proc = json.loads((store / ".noesis" / "processes" / (summary["process"]["id"] + ".json")).read_text())
        assert proc["active_run_id"] is None
        assert proc["last_run_outcome"] == summary["outcome"]
        assert proc["status"] == ("error" if summary["outcome"] == "error" else "idle")
        return ep, summary, final

    return run


@pytest.mark.parametrize("case", ["missing", "file", "root", "subtree", "hash"])
def test_unavailable_pre_skips_dispatch(tmp_path, solve, case, monkeypatch):
    root = tmp_path / "workspace"
    if case == "file":
        root.touch()
    elif case != "missing":
        root.mkdir()
        (root / "visible").touch()
        (root / "private").mkdir()
        if case == "hash":
            def fail(path):
                raise PermissionError("cannot hash")
            monkeypatch.setattr("noesis.infrastructure.snapshot.file_system_gateway._hash_file", fail)
        else:
            deny_scan(monkeypatch, root if case == "root" else root / "private")
    ep, summary, final = solve(root, [ns.no_modifications(), ns.only_modified(["visible"])], calls=0)
    assert (summary["adapter_result"], summary["outcome"]) == ("skipped", "error")
    v = summary["verification"]
    assert v["provided"] and v["passed"] is None and v["error"] == "workspace_unavailable"
    assert v["workspace_diff"] is v["snapshots"] is None and not v["assertions"]
    assert not (ep / "snapshots").exists()
    assert (final["outcome"], final["verification_status"]) == ("error", "not_applicable")


@pytest.mark.parametrize("case", ["post", "adapter_error", "unverified"])
def test_inaccessible_after_effect_preserves_execution(tmp_path, solve, case, monkeypatch):
    root = tmp_path / "workspace"
    private = root / "private"
    private.mkdir(parents=True)
    (root / "visible").touch()
    target = private / "record"
    target.write_text("before")

    def effect():
        target.write_text("after")
        deny_scan(monkeypatch, private)
        if case == "adapter_error":
            raise RuntimeError("after effect")

    class Custom:
        name = "custom"

        def evaluate(self, context):
            pytest.fail("an incomplete observation must not run custom checks")

    checks = None if case == "unverified" else [
        ns.no_modifications(), ns.only_modified(["visible"]), ns.file_exists("visible"),
        ns.file_contains("visible", "sample"), Custom(),
    ]
    ep, summary, final = solve(root, checks, effect, calls=1)
    assert target.read_text() == "after"
    assert (ep / "snapshots/pre.json").exists()
    assert not (ep / "snapshots/post.json").exists()
    assert json.loads((ep / "snapshots/metadata.json").read_text())["snapshot_captured_at"]["post"] is None
    v = summary["verification"]
    assert v["snapshots"] is v["workspace_diff"] is None
    if case == "unverified":
        assert not v["provided"] and v["passed"] is v["error"] is None
        assert (summary["adapter_result"], summary["outcome"]) == ("success", "success_unverified")
        assert (final["outcome"], final["verification_status"]) == ("success", "unverified")
    else:
        assert v["provided"] and v["passed"] is False and v["error"] is None
        assert [(a["name"], a["target"]) for a in v["assertions"]] == [
            ("no_modifications", None), ("only_modified", ["visible"]),
            ("file_exists", "visible"), ("file_contains", "visible"), ("custom", None),
        ]
        assert all(a["passed"] is False and a["reason"] == "workspace_unavailable" for a in v["assertions"])
        if case == "adapter_error":
            assert (summary["adapter_result"], summary["outcome"]) == ("error", "error")
            assert (final["outcome"], final["verification_status"]) == ("error", "not_applicable")
        else:
            assert (summary["adapter_result"], summary["outcome"]) == ("success", "goal_not_achieved")
            assert (final["outcome"], final["verification_status"]) == ("failed", "verified")


@pytest.mark.parametrize("case", ["empty", "unchanged", "modified"])
def test_complete_observation(tmp_path, solve, case):
    root = tmp_path / "workspace"
    root.mkdir()
    path = root / "visible"
    if case != "empty":
        path.write_text("before")

    def effect():
        if case == "modified":
            path.write_text("after")

    _, summary, final = solve(root, ns.no_modifications(), effect, calls=1)
    assert summary["adapter_result"] == "success"
    assert summary["outcome"] == ("goal_not_achieved" if case == "modified" else "success")
    v = summary["verification"]
    assert v["passed"] is (case != "modified") and v["error"] is None
    assert v["workspace_diff"]["modified"] == (["visible"] if case == "modified" else [])
    assert final["outcome"] == ("failed" if case == "modified" else "success")


def test_unrequested_check_does_not_require_directory_coverage(tmp_path, solve):
    ep, summary, final = solve(tmp_path / "missing", None, calls=1)
    assert not (ep / "snapshots").exists()
    assert summary["outcome"] == "success_unverified"
    assert (final["outcome"], final["verification_status"]) == ("success", "unverified")


@pytest.mark.parametrize("failed_phase", ["pre", "post", "optional_pre"])
def test_resume_never_seals_a_previous_attempt_as_current(tmp_path, failed_phase, monkeypatch):
    store = tmp_path / "store"
    ws = tmp_path / "workspace"
    private = ws / "child"
    private.mkdir(parents=True)
    record = private / "record"
    record.write_text("original")
    session = ns.create_session()
    session.configure(runs_dir=str(store), learn_mode="off", learn_home=str(tmp_path / "learn"),
                      governance_mode="enforce", governance_pause_on_veto=True)
    journal = tmp_path / "calls"
    scandir = os.scandir

    class Graph:
        def invoke(self, payload):
            with journal.open("a") as out:
                out.write("effect\n")
            if failed_phase == "post":
                deny_scan(monkeypatch, private)
            else:
                monkeypatch.setattr(os, "scandir", scandir)
            return payload

    graph = Graph()
    eid = session.solve(using=graph, task="Inspect danger", workspace=ws,
                        verify=ns.no_modifications(), intuition=False)
    ep = store / ".noesis" / "episodes" / eid
    shots = ep / "snapshots"
    checkpoint, = (ep / "checkpoints").glob("*/checkpoint.json")
    original = checkpoint.read_bytes()
    assert not journal.exists() and (shots / "pre.json").exists() and (shots / "post.json").exists()
    record.write_text("new")
    if failed_phase != "post":
        deny_scan(monkeypatch, private)
    session.configure(governance_mode="off")
    session.resume_run(eid, checkpoint_id=checkpoint.parent.name, using=graph, workspace=ws,
                       verify=None if failed_phase == "optional_pre" else ns.no_modifications())
    assert checkpoint.read_bytes() == original
    assert ManifestVerifier(strict=True).verify_path(ep / "manifest.json").status == "ok"
    assert (journal.read_text() if journal.exists() else "") == ("" if failed_phase == "pre" else "effect\n")
    assert (shots / "pre.json").exists() == (failed_phase == "post")
    assert (shots / "post.json").exists() == (failed_phase == "optional_pre")
    if (shots / "metadata.json").exists():
        times = json.loads((shots / "metadata.json").read_text())["snapshot_captured_at"]
        assert bool(times["pre"]) == (failed_phase == "post")
        assert bool(times["post"]) == (failed_phase == "optional_pre")


def test_stale_capture_cleanup_respects_seal(tmp_path):
    writer = SnapshotArtifactWriter(
        FileSystemSnapshotGateway(), FileSystemSnapshotMetadataStore(),
        UtcSnapshotClock(), ArtifactImmutabilityGuard(FinalizationSealStatus()),
    )
    ep = tmp_path / "episode"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    for phase in ("pre", "post"):
        writer.capture_and_store(phase=phase, workspace=workspace, run_dir=ep)
    (ep / "final.json").touch()
    before = {p: p.read_bytes() for p in (ep / "snapshots").iterdir()}
    for phase in ("pre", "post"):
        with pytest.raises(ImmutabilityError):
            writer.discard_stale_capture(phase=phase, run_dir=ep)
    assert before == {p: p.read_bytes() for p in (ep / "snapshots").iterdir()}


def test_optional_scan_does_not_mask_a_file_read_failure(tmp_path, monkeypatch):
    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "visible").touch()
    (ws / "private").mkdir()
    deny_scan(monkeypatch, ws / "private")

    def fail(path):
        raise PermissionError("cannot hash")

    monkeypatch.setattr("noesis.infrastructure.snapshot.file_system_gateway._hash_file", fail)
    session = ns.create_session()
    session.configure(runs_dir=str(tmp_path / "store"), learn_mode="off", governance_mode="off")

    class Graph:
        def invoke(self, payload):
            pytest.fail("a previously fatal read failure must not allow dispatch")

    with pytest.raises(SnapshotCaptureError, match="cannot hash"):
        session.solve(task="Inspect", using=Graph(), workspace=ws, intuition=False)
