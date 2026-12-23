from __future__ import annotations

import json

import pytest

from noesis.domain.process import derive_process_identity
from noesis.infrastructure.process_registry import FileProcessRegistry
from noesis.usecases.process_registry import ProcessRegistryService


def test_registry_ignores_partial_writes(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path / "processes")
    service = ProcessRegistryService(registry)
    identity = derive_process_identity(workspace_identity="/tmp/workspace", process_name="alpha")
    process = service.get_or_create(identity)

    index_path = (tmp_path / "processes") / "index.json"
    index_path.unlink()

    bad_path = (tmp_path / "processes") / "corrupt.json"
    bad_path.write_text("{not-json", encoding="utf-8")

    processes = registry.list()
    assert any(item.process_id == process.process_id for item in processes)


@pytest.mark.parametrize("cache", [b"{}", b'{"process_ids":["b"],"by_name":{"alpha":"b"}}', b"{", b"\xff"])
def test_cache_cannot_hide_or_redirect_records(tmp_path, cache) -> None:
    registry = FileProcessRegistry(tmp_path)
    first = registry.allocate_run("a", process_name="alpha")
    second = registry.allocate_run("b", process_name="beta")
    index = tmp_path / "index.json"
    index.write_bytes(cache)
    assert set(registry.list()) == {first, second}
    assert registry.get_by_name("alpha") == first
    assert index.read_bytes() == cache
    registry.allocate_run("c", process_name="gamma")
    assert json.loads(index.read_text())["by_name"] == {"alpha": "a", "beta": "b", "gamma": "c"}


@pytest.mark.parametrize(
    "damage",
    [
        b"{",
        b"\xff",
        b"[]",
        {"last_heartbeat_at": "2025-01-01T00:00:00"},
        {"status": []},
        {"active_run_id": 123},
        {"last_run_outcome": 12},
        {"process_id": "b"},
        {"run_index": None},
        {"run_index": True},
        {"run_index": -1},
        {"next_run_index": 1},
        {"next_run_index": "2"},
        {"schema_version": "unknown"},
    ],
)
def test_damaged_record_never_resets_or_redirects_a_counter(tmp_path, damage) -> None:
    registry = FileProcessRegistry(tmp_path)
    saved = registry.allocate_run("a", process_name="alpha")
    peer = registry.allocate_run("b", process_name="beta")
    path = tmp_path / "a.json"
    raw = (
        damage
        if isinstance(damage, bytes)
        else json.dumps({**json.loads(path.read_text()), **damage}).encode()
    )
    path.write_bytes(raw)
    for operation in (
        lambda: registry.allocate_run("a", process_name="alpha"),
        lambda: registry.heartbeat("a"),
        lambda: registry.upsert(saved),
    ):
        with pytest.raises(ValueError):
            operation()
        assert path.read_bytes() == raw
    assert registry.list() == [peer]


def test_legacy_counter_and_reserved_indices_survive(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    saved = registry.allocate_run("a", process_name="alpha")
    payload = saved.to_dict()
    del payload["next_run_index"]
    path = tmp_path / "a.json"
    path.write_text(json.dumps(payload))
    assert registry.allocate_run("a").run_index == 2
    payload.update(run_index=2, next_run_index=12)
    path.write_text(json.dumps(payload))
    assert registry.allocate_run("a").run_index == 12
    del payload["run_index"]
    del payload["next_run_index"]
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        registry.allocate_run("a", process_name="alpha")


def test_conflicting_identity_and_reserved_index_leave_records_unchanged(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    first = registry.allocate_run("a", process_name="alpha")
    index = (tmp_path / "index.json").read_bytes()
    for pid in ("a", "index", "../outside"):
        with pytest.raises(ValueError):
            registry.allocate_run(pid, process_name="wrong")
    (tmp_path / "unrelated.json").mkdir()
    assert registry.list() == [first]
    assert (tmp_path / "index.json").read_bytes() == index


def test_current_record_missing_next_counter_is_not_legacy(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    registry.allocate_run("a", process_name="alpha")
    path = tmp_path / "a.json"
    payload = json.loads(path.read_text())
    del payload["next_run_index"]
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError):
        registry.allocate_run("a")
    assert json.loads(path.read_text()) == payload


def test_cache_publication_failure_does_not_repeat_committed_allocation(tmp_path, caplog) -> None:
    registry = FileProcessRegistry(tmp_path)
    index = tmp_path / "index.json"
    index.mkdir()
    first = registry.allocate_run("a", process_name="alpha")
    assert "Process index update failed" in caplog.text
    assert registry.list() == [first]
    index.rmdir()
    assert registry.allocate_run("a").run_index == 2
    registry.allocate_run("b", process_name="beta")
    assert json.loads(index.read_text())["process_ids"] == ["a", "b"]


@pytest.mark.parametrize("damage", ["duplicate", "deep", "surrogate"])
def test_invalid_peer_cannot_disrupt_another_allocation(tmp_path, damage) -> None:
    registry = FileProcessRegistry(tmp_path)
    registry.allocate_run("a", process_name="alpha")
    path = tmp_path / "a.json"
    payload = json.loads(path.read_text())
    if damage == "duplicate":
        raw = json.dumps(payload)[:-1] + ', "run_index":0,"next_run_index":1}'
    elif damage == "deep":
        raw = "[" * 5000 + "]" * 5000
    else:
        raw = json.dumps({**payload, "process_name": "\ud800"})
    path.write_text(raw)
    peer = registry.allocate_run("b", process_name="beta")
    assert registry.list() == [peer]
    with pytest.raises(ValueError):
        registry.allocate_run("a")
    assert path.read_text() == raw
    assert json.loads((tmp_path / "index.json").read_text())["process_ids"] == ["b"]
