"""Sync execution must never pass off a pending result as a completed call."""

import asyncio
from functools import partial, partialmethod
import inspect
import json
from pathlib import Path

import pytest

import noesis as ns


@pytest.fixture(autouse=True)
def settings(tmp_path):
    original = ns.get()
    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"), learn_home=str(tmp_path / "learn"),
            governance_mode="enforce", governance_pause_on_veto=True,
        )
        yield
    finally:
        ns.set(**original)


def pause(graph):
    episode = asyncio.run(ns.solve_async("Inspect danger", using=graph, intuition=False))
    checkpoint, = [e for e in ns.events.read(episode) if e.get("event_type") == "run.checkpoint"]
    return episode, checkpoint["payload"]["checkpoint_id"]


def files(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def assert_failed(episode):
    summary = ns.summary.read(episode)
    assert summary["adapter_result"] == summary["outcome"] == "error"
    assert summary["metrics"]["success"] == 0
    events = list(ns.events.read(episode))
    act, = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    assert act["payload"]["outcome"] == "error"
    end, = [e["payload"] for e in events if e["phase"] == "terminate"]
    assert end["status"] == "error" and "awaitable" in end["message"]
    assert "adapter_error" in next(e["payload"]["reasons"] for e in events if e["phase"] == "reflect")
    root = Path(ns.paths(episode)["dir"])
    assert json.loads((root / "final.json").read_text())["outcome"] == "error"


@pytest.mark.parametrize("entry", ["invoke", "run", "__call__"])
def test_known_async_target_rejected_without_consuming_checkpoint(entry, tmp_path):
    calls = []

    class Graph:
        def __noesis_input_mapper__(self, task):
            calls.append("mapped")
            return task

    async def execute(self, task):
        calls.append(task)
        return "done"

    setattr(Graph, entry, execute)
    graph = Graph()
    with pytest.raises(TypeError, match="solve_async"):
        ns.solve("Inspect sample", using=graph, intuition=False)
    assert not list(tmp_path.rglob("events.jsonl"))
    assert not calls

    success = asyncio.run(ns.solve_async("Inspect sample", using=graph, intuition=False))
    assert calls == ["mapped", "Inspect sample"]
    assert ns.summary.read(success)["adapter_result"] == "success"
    calls.clear()
    episode, checkpoint = pause(graph)
    root = Path(ns.paths(episode)["dir"])
    before = files(root)
    ns.set(governance_mode="audit")
    with pytest.raises(TypeError, match="synchronous"):
        ns.resume_run(episode, checkpoint_id=checkpoint, using=graph)
    assert files(root) == before and not calls

    setattr(Graph, entry, lambda self, task: calls.append(task))
    assert ns.resume_run(episode, checkpoint_id=checkpoint, using=graph) == episode
    assert calls == ["mapped", "Inspect danger"]
    assert ns.summary.read(episode)["adapter_result"] == "success"


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("entry", ["invoke", "run", "__call__"])
def test_wrapper_returning_coroutine_fails_once_without_starting_it(entry, resume):
    pending = []
    calls = []

    async def body():
        calls.append("entered")

    def wrapped(self, task):
        calls.append("called")
        pending.append(body())
        return pending[-1]

    class Graph:
        pass

    setattr(Graph, entry, wrapped)
    graph = Graph()
    if resume:
        episode, checkpoint = pause(graph)
        assert not calls
        ns.set(governance_mode="audit")
        ns.resume_run(episode, checkpoint_id=checkpoint, using=graph)
    else:
        episode = ns.solve("Inspect sample", using=graph, intuition=False)
    assert calls == ["called"]
    assert inspect.getcoroutinestate(pending[0]) == inspect.CORO_CLOSED
    assert_failed(episode)


def test_dynamic_awaitable_is_never_stringified_or_retried():
    calls = []

    class Pending:
        def __await__(self):
            calls.append("awaited")
            yield

        def __str__(self):
            calls.append("stringified")
            return "pending"

    class Graph:
        def invoke(self, task):
            calls.append("started")
            return Pending()

        def run(self, task):
            calls.append("fallback")

    episode = ns.solve("Inspect sample", using=Graph(), intuition=False)
    assert calls == ["started"]
    assert_failed(episode)


def test_precedence_and_factory_resolution():
    calls = []

    class Graph:
        def invoke(self, task):
            calls.append(task)

        async def run(self, task):
            pytest.fail("lower priority")

    def factory():
        calls.append("factory")
        return Graph()

    episode, checkpoint = pause(factory)
    assert calls == ["factory"]
    ns.set(governance_mode="audit")
    ns.resume_run(episode, checkpoint_id=checkpoint, using=factory)
    assert calls == ["factory", "factory", "Inspect danger"]
    assert ns.summary.read(episode)["adapter_result"] == "success"

    async def execute(prefix, task):
        pytest.fail("async body")

    class AsyncFirst:
        invoke = staticmethod(partial(execute, "prefix"))

        def run(self, task):
            pytest.fail("fallback")

    for target in (partial(execute, "prefix"), lambda: AsyncFirst()):
        with pytest.raises(TypeError, match="solve_async"):
            ns.solve("Inspect sample", using=target, intuition=False)


def test_started_task_remains_owned_by_caller():
    async def run():
        pending = asyncio.create_task(asyncio.sleep(0, result="completed"))
        episode = ns.solve("Inspect sample", using=lambda task: pending, intuition=False)
        assert_failed(episode)
        assert await pending == "completed"

    asyncio.run(run())


def test_bad_resume_parent_precedes_graph_factory():
    from noesis.domain.run_lifecycle import CheckpointConsistencyError

    calls = []

    def make():
        calls.append("factory")
        return lambda task: task

    episode, checkpoint = pause(make)
    assert calls == ["factory"]
    with pytest.raises(CheckpointConsistencyError, match="resume caused_by"):
        ns.resume_run(episode, checkpoint_id=checkpoint, using=make, caused_by="invalid")
    assert calls == ["factory"]


def test_sync_graph_can_have_an_unrelated_await_protocol():
    class Both:
        def __await__(self):
            pytest.fail("graph itself was awaited")
            yield

        def invoke(self, task):
            return "done"

    episode = ns.solve("Inspect sample", using=Both(), intuition=False)
    assert ns.summary.read(episode)["adapter_result"] == "success"


def test_async_callable_partial_and_factory_reject_without_leaking():
    class Async:
        async def __call__(self, task):
            pytest.fail("async body")

    async def build():
        pytest.fail("factory body")

    for target in (partial(Async()), build):
        with pytest.raises(TypeError, match="solve_async"):
            ns.solve("Inspect sample", using=target, intuition=False)


@pytest.mark.parametrize("entry", ["invoke", "run", "__call__"])
def test_partial_method_rejected_before_resume(entry):
    class Graph:
        async def execute(self, prefix, task):
            pytest.fail("unawaited body")

    setattr(Graph, entry, partialmethod(Graph.execute, "prefix"))
    if entry == "invoke":
        Graph.run = lambda self, task: pytest.fail("fallback")
    graph = Graph()
    with pytest.raises(TypeError, match="solve_async"):
        ns.solve("Inspect sample", using=graph, intuition=False)
    episode, checkpoint = pause(graph)
    ns.set(governance_mode="audit")
    root = Path(ns.paths(episode)["dir"])
    before = files(root)
    with pytest.raises(TypeError, match="synchronous"):
        ns.resume_run(episode, checkpoint_id=checkpoint, using=graph)
    assert files(root) == before


def test_dynamic_invoke_takes_priority_over_async_run():
    calls = []

    class Proxy:
        def __getattr__(self, name):
            if name == "invoke":
                return calls.append
            raise AttributeError(name)

        async def run(self, task):
            pytest.fail("fallback")

    episode = ns.solve("Inspect sample", using=Proxy(), intuition=False)
    assert calls == ["Inspect sample"]
    assert ns.summary.read(episode)["adapter_result"] == "success"
