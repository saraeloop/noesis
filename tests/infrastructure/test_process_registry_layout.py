from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path

import pytest

from noesis.domain.process import Process
from noesis.infrastructure.layout_migration import migrate_layout
from noesis.infrastructure.process_registry import (
    FileProcessRegistry,
    FileProcessRegistryFactory,
    list_processes,
)
from noesis.runtime.paths import resolve_noesis_paths


def _write(root: Path, record: Process, *, nested: bool = True) -> Path:
    path = root / record.process_id / "process.json" if nested else root / f"{record.process_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record.to_dict()), encoding="utf-8")
    return path


def _snapshot(root: Path):
    return {p.relative_to(root): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def test_lookup_is_read_only_and_keeps_both_layouts_visible(tmp_path):
    root = tmp_path / "processes"
    registry = FileProcessRegistry(root)
    assert registry.get("a") is None
    assert not registry.list()
    assert not root.exists()
    a = Process("a", "daily", run_index=3, next_run_index=12)
    b = Process("b", "other")
    _write(root, a)
    _write(root, b, nested=False)
    (root / "index.json").write_text('{"process_ids":["b"]}')
    before = _snapshot(root)
    assert registry.get("a") == a
    assert registry.get_by_name("daily") == a
    assert registry.list() == [a, b]
    assert _snapshot(root) == before
    registry.allocate_run("c", process_name="third")
    assert json.loads((root / "index.json").read_text())["process_ids"] == ["a", "b", "c"]
    assert (root / "c.json").is_file()


@pytest.mark.parametrize("copies", [1, 2])
def test_nested_identity_has_no_flat_writer_even_for_equal_copies(tmp_path, copies):
    record = Process("p", "daily", run_index=4, next_run_index=11)
    _write(tmp_path, record)
    if copies == 2:
        _write(tmp_path, record, nested=False)
    registry = FileProcessRegistry(tmp_path)
    assert registry.list() == [record]
    before = _snapshot(tmp_path)
    for operation in (
        lambda: registry.allocate_run("p", process_name="daily"),
        lambda: registry.heartbeat("p"),
        lambda: registry.upsert(record),
        lambda: registry.update_process("p", lambda _: pytest.fail("callback ran")),
    ):
        with pytest.raises(ValueError, match="nested"):
            operation()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("damage", ["missing", "truncated", "different", "wrong-id", "duplicate-key"])
def test_partial_or_conflicting_nested_record_never_falls_back_to_flat(tmp_path, damage):
    record = Process("p", "daily", run_index=8, next_run_index=12)
    peer = Process("other", "peer")
    _write(tmp_path, peer, nested=False)
    _write(tmp_path, record, nested=False)
    path = _write(tmp_path, record)
    if damage == "missing":
        path.unlink()
    elif damage == "truncated":
        path.write_text("{")
    elif damage == "different":
        _write(tmp_path, replace(record, next_run_index=17))
    elif damage == "wrong-id":
        path.write_text(json.dumps(peer.to_dict()))
    else:
        path.write_text(path.read_text()[:-1] + ', "run_index":0}')
    before = _snapshot(tmp_path)
    registry = FileProcessRegistry(tmp_path)
    with pytest.raises(ValueError):
        registry.get("p")
    with pytest.raises(ValueError):
        registry.allocate_run("p")
    assert registry.list() == [peer]
    assert _snapshot(tmp_path) == before


def test_registry_rejects_redirected_record_paths(tmp_path):
    registry = FileProcessRegistry(tmp_path / "processes")
    other = tmp_path / "other"
    path = _write(other, Process("p", "daily"))
    registry.root.mkdir(exist_ok=True)
    link = registry.root / "p"
    link.symlink_to(path.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        registry.get("p")
    link.unlink()
    link.mkdir()
    (link / "process.json").symlink_to(path)
    with pytest.raises(ValueError):
        registry.get("p")
    with pytest.raises(ValueError):
        registry.get("..")


@pytest.mark.parametrize("nested", [False, True])
def test_legacy_roots_are_visible_without_import_or_counter_reset(tmp_path, nested):
    legacy = tmp_path / "processes"
    legacy_record = Process("legacy", "old", run_index=2, next_run_index=6)
    _write(legacy, legacy_record, nested=nested)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    registry = FileProcessRegistryFactory().create(layout)
    assert registry.get("legacy") == legacy_record
    assert list_processes(layout) == [legacy_record]
    assert not layout.processes_dir.exists()
    with pytest.raises(ValueError, match="nested" if nested else "legacy"):
        registry.allocate_run("legacy", process_name="old")
    assert not layout.processes_dir.exists()
    registry.allocate_run("new", process_name="current")
    assert json.loads((layout.processes_dir / "index.json").read_text())["process_ids"] == ["new"]


def test_canonical_successor_must_account_for_legacy_reservations(tmp_path):
    old = Process("p", "daily", run_index=2, next_run_index=9)
    _write(tmp_path / "processes", old, nested=False)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    registry = FileProcessRegistryFactory().create(layout)
    _write(layout.processes_dir, old, nested=False)
    newer = registry.allocate_run("p", run_id="new")
    assert newer.run_index == 9
    assert list_processes(layout) == [newer]
    _write(tmp_path / "processes", replace(old, next_run_index=12), nested=False)
    with pytest.raises(ValueError):
        registry.get("p")
    with pytest.raises(ValueError):
        registry.allocate_run("p")
    assert list_processes(layout) == []


def test_legacy_copy_cannot_create_a_second_writable_path(tmp_path):
    old = Process("p", "daily")
    _write(tmp_path / "processes", old, nested=False)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    path = _write(layout.processes_dir, replace(old, run_index=1, next_run_index=2))
    before = path.read_bytes()
    for _ in range(2):
        result = migrate_layout(layout)
        assert result.processes_copied == 0
        assert any("nested" in warning for warning in result.warnings)
        assert not (layout.processes_dir / "p.json").exists()
        assert path.read_bytes() == before


def test_alias_and_mixed_layout_preserve_one_flat_counter(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "processes"
    record = Process("nested", "label", run_index=11, next_run_index=20)
    nested = _write(root, record)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    registries = [FileProcessRegistry(root), FileProcessRegistry(alias)]

    def allocate(index):
        registry = registries[index % 2]
        assert registry.get("nested") == record
        with pytest.raises(ValueError, match="nested"):
            registry.allocate_run("nested", process_name="label")
        return registry.allocate_run("flat", process_name="label").run_index

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert sorted(pool.map(allocate, range(12))) == list(range(1, 13))
    assert registries[0].get("flat").next_run_index == 13
    assert registries[0].get_by_name("label") == record
    assert not (root / "nested.lock").exists()
    assert not (root / "nested.json").exists()
    assert json.loads(nested.read_text()) == record.to_dict()


def test_migrated_active_run_remains_readable_after_completion(tmp_path):
    from noesis.usecases.process_registry import ProcessRegistryService

    record = Process("p", "daily", status="running", run_index=2, next_run_index=9, active_run_id="ep_one")
    source = _write(tmp_path / "processes", record, nested=False)
    layout = resolve_noesis_paths(workspace=None, runs_dir=tmp_path)
    assert migrate_layout(layout).processes_copied == 1
    registry = FileProcessRegistryFactory().create(layout)
    service = ProcessRegistryService(registry)
    beat = service.heartbeat("p", run_id="ep_one", run_index=2)
    assert registry.get("p") == beat
    done = service.end_run("p", run_id="ep_one", run_index=2, outcome="success")
    assert registry.get("p") == done
    registry.upsert(replace(done, next_run_index=13))
    assert registry.get("p").next_run_index == 13
    before = _snapshot(tmp_path)
    with pytest.raises(ValueError):
        registry.upsert(replace(done, next_run_index=13, process_name="renamed"))
    assert _snapshot(tmp_path) == before
    assert registry.allocate_run("p").run_index == 13
    assert json.loads(source.read_text()) == record.to_dict()


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("legacy", ["processes", "runs/processes"])
def test_all_supported_store_spellings_protect_the_same_history(tmp_path, nested, legacy):
    record = Process("p", "daily", run_index=2, next_run_index=9)
    _write(tmp_path / legacy, record, nested=nested)
    root = tmp_path / ".noesis"
    for runs_dir in (tmp_path, root, root / "episodes"):
        layout = resolve_noesis_paths(workspace=tmp_path, runs_dir=runs_dir)
        registry = FileProcessRegistryFactory().create(layout)
        assert registry.get("p") == record
        with pytest.raises(ValueError):
            registry.allocate_run("p", process_name="daily")
    assert not root.exists()


def test_migration_does_not_shadow_nested_legacy_or_import_cache(tmp_path):
    record = Process("p", "daily", run_index=2, next_run_index=9)
    _write(tmp_path / "processes", record, nested=False)
    _write(tmp_path / "runs/processes", record)
    _write(tmp_path / "runs/processes", Process("q", "other"))
    (tmp_path / "processes/index.json").write_text('{"process_ids":["p","q"]}')
    layout = resolve_noesis_paths(workspace=tmp_path, runs_dir=tmp_path)
    result = migrate_layout(layout)
    assert not list(layout.processes_dir.iterdir())
    assert result.processes_copied == 0
    assert len(result.warnings) == 2


def test_migration_rejects_redirects_and_conflicting_sources(tmp_path):
    record = Process("p", "daily", run_index=2, next_run_index=9)
    source = _write(tmp_path / "processes", record, nested=False)
    _write(tmp_path / "runs/processes", replace(record, next_run_index=14), nested=False)
    (source.parent / "link.json").symlink_to(source)
    _write(tmp_path / "processes", Process("q", "other"), nested=False)
    layout = resolve_noesis_paths(workspace=tmp_path, runs_dir=tmp_path)
    layout.processes_dir.mkdir(parents=True)
    target = layout.processes_dir / "q.json"
    target.symlink_to(tmp_path / "outside")
    result = migrate_layout(layout)
    assert result.processes_copied == 0
    assert len(result.warnings) == 3
    assert not (tmp_path / "outside").exists()
    assert list(layout.processes_dir.iterdir()) == [target]


@pytest.mark.parametrize("reverse", [False, True])
def test_two_legacy_generations_have_no_implicit_migration_winner(tmp_path, reverse):
    older = Process("p", "daily", run_index=2, next_run_index=3)
    newer = replace(older, run_index=9, next_run_index=10)
    first, second = (older, newer) if reverse else (newer, older)
    _write(tmp_path / "processes", first, nested=False)
    _write(tmp_path / "runs/processes", second, nested=False)
    layout = resolve_noesis_paths(workspace=tmp_path, runs_dir=tmp_path)
    result = migrate_layout(layout)
    assert result.processes_copied == 0
    assert result.warnings
    assert not (layout.processes_dir / "p.json").exists()


def test_flat_suffix_ids_do_not_collide_with_ordinary_files(tmp_path):
    registry = FileProcessRegistry(tmp_path)
    ids = ["p", "p.lock", "p.json", "index.lock"]
    for pid in ids:
        registry.allocate_run(pid, process_name=pid)
    assert {p.process_id for p in registry.list()} == set(ids)


def test_unreadable_peer_does_not_hide_healthy_records(tmp_path, monkeypatch):
    registry = FileProcessRegistry(tmp_path)
    healthy = registry.allocate_run("healthy", process_name="daily")
    blocked = _write(tmp_path, Process("blocked", "other"))
    read = Path.read_text

    def unreadable(path, *args, **kwargs):
        if path == blocked:
            raise PermissionError(path)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(PermissionError):
        registry.get("blocked")
    assert registry.list() == [healthy]


@pytest.mark.parametrize(
    "legacy", ["processes", ".noesis/episodes/processes", ".noesis/episodes/runs/processes"]
)
def test_symlinked_store_preserves_physical_and_previous_search_roots(tmp_path, legacy):
    owner = tmp_path / "physical"
    alias = tmp_path / "alias"
    alias.mkdir()
    (owner / ".noesis" / "episodes").mkdir(parents=True)
    (alias / ".noesis").symlink_to(owner / ".noesis", target_is_directory=True)
    record = Process("p", "daily", run_index=8, next_run_index=15)
    _write(owner / legacy, record, nested=False)
    for runs in (alias, alias / ".noesis", alias / ".noesis/episodes", owner):
        layout = resolve_noesis_paths(workspace=alias, runs_dir=runs)
        registry = FileProcessRegistryFactory().create(layout)
        assert registry.get("p") == record
        with pytest.raises(ValueError):
            registry.allocate_run("p", process_name="daily")
    assert not (owner / ".noesis/processes").exists()


@pytest.mark.parametrize("conflict", ["reservation", "active"])
def test_newer_canonical_does_not_hide_conflicting_legacy_generations(tmp_path, conflict):
    original = Process("p", "daily", run_index=2, next_run_index=9, status="running", active_run_id="A")
    other = replace(original, active_run_id="B")
    if conflict == "reservation":
        other = replace(other, run_index=4, next_run_index=5)
    _write(tmp_path / "processes", original, nested=False)
    _write(tmp_path / "runs/processes", other, nested=False)
    layout = resolve_noesis_paths(workspace=tmp_path, runs_dir=tmp_path)
    current = replace(original, run_index=9, next_run_index=10, active_run_id="C")
    _write(layout.processes_dir, current, nested=False)
    registry = FileProcessRegistryFactory().create(layout)
    with pytest.raises(ValueError):
        registry.get("p")
    with pytest.raises(ValueError):
        registry.allocate_run("p")
    assert registry.list() == []
    assert FileProcessRegistry(layout.processes_dir).get("p") == current


@pytest.mark.parametrize("fixed_workspace", [False, True])
def test_linked_layout_retains_alias_side_legacy_history(tmp_path, fixed_workspace):
    physical = tmp_path / "physical"
    alias = tmp_path / "alias"
    (physical / ".noesis/episodes").mkdir(parents=True)
    alias.mkdir()
    (alias / ".noesis").symlink_to(physical / ".noesis", target_is_directory=True)
    record = Process("p", "daily", run_index=8, next_run_index=15)
    _write(alias / "processes", record, nested=False)
    runs = [alias, alias / ".noesis", alias / ".noesis/episodes"]
    if fixed_workspace:
        runs.append(physical)
    for path in runs:
        layout = resolve_noesis_paths(workspace=alias if fixed_workspace else None, runs_dir=path)
        registry = FileProcessRegistryFactory().create(layout)
        assert registry.get("p") == record
        with pytest.raises(ValueError):
            registry.allocate_run("p", process_name="daily")
    assert not (physical / ".noesis/processes").exists()
