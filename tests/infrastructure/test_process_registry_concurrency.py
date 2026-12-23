from __future__ import annotations

import json
import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta

from noesis.domain.process import derive_process_identity
from noesis.infrastructure.process_registry import FileProcessRegistry
from noesis.usecases.process_registry import ProcessRegistryService


def test_allocate_run_index_is_unique_under_concurrency(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path / "processes")
    service = ProcessRegistryService(registry)
    identity = derive_process_identity(workspace_identity="/tmp/workspace", process_name="alpha")

    def _allocate(i: int) -> int:
        record = service.allocate_run(identity, run_id=f"ep-{i}")
        return record.run_index

    workers = 8
    with ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(_allocate, range(workers)))

    assert len(set(results)) == workers
    assert sorted(results) == list(range(1, workers + 1))


def test_delayed_snapshot_cannot_rewind_an_intervening_allocation(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    service = ProcessRegistryService(registry)
    identity = derive_process_identity(workspace_identity="alpha")

    # A v1 port wrapper delays its write until another allocator has committed.
    class Delayed:
        def get(self, process_id):
            return registry.get(process_id)

        def upsert(self, process):
            service.allocate_run(identity, run_id="second")
            registry.upsert(process)

    first = service.allocate_run(identity, run_id="first")
    ProcessRegistryService(Delayed()).end_run(first.process_id, run_id="first", outcome="error")
    current = registry.get(first.process_id)
    assert (current.run_index, current.active_run_id, current.status) == (2, "second", "running")
    assert current.last_run_outcome is None
    assert service.allocate_run(identity, run_id="third").run_index == 3


def test_delayed_create_cannot_reset_an_existing_run(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    service = ProcessRegistryService(registry)
    identity = derive_process_identity(workspace_identity="alpha")
    initial = service.get_or_create(identity)
    active = service.start_run(initial.process_id, run_id="first")
    registry.upsert(initial)
    assert registry.get(initial.process_id) == active


def test_old_and_duplicate_completions_are_no_ops(tmp_path) -> None:
    service = ProcessRegistryService(FileProcessRegistry(tmp_path))
    identity = derive_process_identity(workspace_identity="alpha")
    pid = identity.process_id
    service.allocate_run(identity, run_id="first")
    second = service.allocate_run(identity, run_id="second")
    assert service.end_run(pid, run_id="first", outcome="error", status="error") == second
    done = service.end_run(pid, run_id="second", outcome="ok")
    for old in ("first", "second"):
        assert service.end_run(pid, run_id=old, outcome="error", status="error") == done
    assert service.registry.get(pid) == done


def test_only_current_run_heartbeat_refreshes_liveness(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    service = ProcessRegistryService(registry)
    identity = derive_process_identity(workspace_identity="alpha")
    service.allocate_run(identity, run_id="first")
    active = service.allocate_run(identity, run_id="second")
    pid = identity.process_id
    later = active.last_seen_at + timedelta(seconds=30)
    service.now = registry.now = lambda: later
    assert service.heartbeat(pid, run_id="first") == active
    refreshed = service.heartbeat(pid, run_id="second")
    assert refreshed.last_heartbeat_at == later
    assert refreshed.run_index == 2
    done = service.end_run(pid, run_id="second", outcome="ok")
    assert service.heartbeat(pid, run_id="second") == done
    assert registry.get(pid) == done


def _race(root, worker, barrier, results):
    service = ProcessRegistryService(FileProcessRegistry(root))
    identity = derive_process_identity(workspace_identity="shared")
    other = derive_process_identity(workspace_identity=str(worker), process_name="shared-label")
    barrier.wait(timeout=20)
    service.get_or_create(identity)
    service.allocate_run(other, run_id=f"other-{worker}")
    indices = []
    for i in range(4):
        run_id = f"run-{worker}-{i}"
        current = service.start_run(identity.process_id, run_id=run_id)
        indices.append(current.run_index)
        service.heartbeat(identity.process_id, run_id=run_id, run_index=current.run_index)
        service.end_run(identity.process_id, run_id=run_id, outcome=run_id)
    results.put(indices)


def test_process_writers_share_counters_and_index(tmp_path) -> None:
    ctx = multiprocessing.get_context("spawn")
    workers = 4
    barrier, results = ctx.Barrier(workers), ctx.Queue()
    children = [ctx.Process(target=_race, args=(tmp_path, i, barrier, results)) for i in range(workers)]
    try:
        for child in children:
            child.start()
        for child in children:
            child.join(timeout=30)
            assert child.exitcode == 0
        indices = [index for _ in children for index in results.get(timeout=5)]
    finally:
        for child in children:
            if child.is_alive():
                child.terminate()
                child.join(timeout=5)
        results.close()

    assert sorted(indices) == list(range(1, workers * 4 + 1))
    registry = FileProcessRegistry(tmp_path)
    shared = registry.get(derive_process_identity(workspace_identity="shared").process_id)
    assert (shared.run_index, shared.next_run_index, shared.status) == (
        len(indices),
        len(indices) + 1,
        "idle",
    )
    ids = {item.process_id for item in registry.list()}
    assert len(ids) == workers + 1
    index = json.loads((tmp_path / "index.json").read_text())
    assert sorted(index["process_ids"]) == sorted(ids)
    label_id = registry.get_by_name("shared-label").process_id
    assert index["by_name"]["shared-label"] == label_id
    (tmp_path / "index.json").unlink()
    assert registry.get_by_name("shared-label").process_id == label_id


def test_reused_episode_id_does_not_give_an_old_worker_ownership(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    service = ProcessRegistryService(registry)
    first = registry.allocate_run("a", process_name="alpha", run_id="repeat")
    second = registry.allocate_run("a", run_id="repeat")
    assert service.heartbeat("a", run_id="repeat", run_index=first.run_index) == second
    assert service.end_run("a", run_id="repeat", run_index=first.run_index, outcome="error") == second
    done = service.end_run("a", run_id="repeat", run_index=second.run_index, outcome="ok")
    registry.upsert(second)
    assert registry.get("a") == done
    assert done.last_run_outcome == "ok"


def test_legacy_port_preserves_heartbeat_callback(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    registry.allocate_run("a", process_name="alpha", run_id="current")
    calls = []

    class Legacy:
        get = registry.get

        def heartbeat(self, pid):
            calls.append(pid)
            return registry.heartbeat(pid)

    service = ProcessRegistryService(Legacy())
    service.heartbeat("a", run_id="old")
    service.heartbeat("a", run_id="current")
    assert calls == ["a"]


def test_delayed_legacy_completion_cannot_replace_a_finished_outcome(tmp_path) -> None:
    registry = FileProcessRegistry(tmp_path)
    service = ProcessRegistryService(registry)
    registry.allocate_run("a", process_name="alpha", run_id="first")
    committed = []

    class Delayed:
        get = registry.get

        def upsert(self, process):
            committed.append(service.end_run("a", run_id="first", outcome="ok"))
            registry.upsert(process)

    result = ProcessRegistryService(Delayed()).end_run("a", run_id="first", outcome="error", status="error")
    assert registry.get("a") == committed[0] == result
    registry.upsert(replace(result, process_name="renamed"))
    assert registry.get_by_name("renamed") == replace(result, process_name="renamed")
    assert registry.get_by_name("alpha") is None
