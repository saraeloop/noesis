"""Count physical effects independently of the governed action trace."""

import asyncio
from functools import partial, partialmethod, wraps
import inspect
import json
from pathlib import Path

import pytest

import noesis as ns
from noesis.runtime.actuation_registry import get_actuation_registry


@pytest.fixture(params=["shell", "adapter"])
def dispatch(request, tmp_path, monkeypatch):
    original = ns.get()
    kind = request.param

    def run(executor, goal="Append one marker"):
        monkeypatch.setattr(get_actuation_registry(), f"{kind}_executor", executor)
        return ns.governed_act(goal=goal, kind=kind, payload={"command": "record"})

    try:
        ns.set(
            runs_dir=str(tmp_path / "runs"), learn_home=str(tmp_path / "learn"),
            planner_mode="minimal", governance_mode="enforce", governance_pause_on_veto=False,
        )
        yield run
    finally:
        ns.set(**original)


def _failed_episode(root: Path, adapter: str):
    events_file, = root.rglob("events.jsonl")
    episode = events_file.parent
    events = [json.loads(line) for line in events_file.read_text().splitlines()]
    summary = json.loads((episode / "summary.json").read_text())
    assert summary["adapter_result"] == adapter
    assert summary["outcome"] == "error"
    assert json.loads((episode / "state.json").read_text())["outcomes"]["status"] == "error"
    final = json.loads((episode / "final.json").read_text())
    assert final["outcome"] == "error"
    assert final["verification_status"] == "not_applicable"
    assert summary["metrics"]["success"] == 0
    assert (episode / "manifest.json").is_file()
    end, = [e for e in events if e["phase"] == "terminate"]
    assert end["payload"]["status"] == "error"
    return events


def test_body_type_error_after_effect_never_retries(dispatch, tmp_path):
    journal = tmp_path / "effects"
    original = TypeError("executor failed after writing")

    def executor(command):
        with journal.open("a", encoding="utf-8") as stream:
            print(type(command).__name__, file=stream)
        if isinstance(command, str):
            raise original
        return "second dispatch"

    try:
        dispatch(executor)
    except TypeError as exc:
        assert exc is original
    else:
        pytest.fail(f"unexpected success with journal {journal.read_text().splitlines()}")

    assert journal.read_text().splitlines() == ["str"]
    _assert_attempt_failed(tmp_path)


def test_keyword_only_body_error_is_preserved(dispatch):
    original = TypeError("original cause")

    def executor(*, command):
        raise original

    with pytest.raises(TypeError) as error:
        dispatch(executor)
    assert error.value is original


def test_incompatible_executor_is_rejected_without_act(dispatch, tmp_path):
    def executor(*, unrelated):
        pytest.fail("unexpected dispatch")

    with pytest.raises(TypeError):
        dispatch(executor)
    events = _failed_episode(tmp_path, "skipped")
    assert not any(e["phase"] == "act" for e in events)


def test_governance_precedes_signature_lookup(dispatch):
    class Executor:
        @property
        def __signature__(self):
            pytest.fail("signature lookup before veto")

        def __call__(self, **kwargs):
            pytest.fail("dispatch after veto")

    with pytest.raises(ns.NoesisVeto):
        dispatch(Executor(), goal="Danger operation: delete production database")


def test_positional_mapping_executor(dispatch):
    def executor(payload, /):
        return payload

    assert dispatch(executor) == {"command": "record"}


@pytest.mark.parametrize("form", ["function", "partial", "object", "partialmethod", "static", "class"])
def test_async_executor_rejected_before_dispatch(dispatch, tmp_path, form):
    async def execute(*args, **kwargs):
        pytest.fail("async body entered")

    class Executor:
        __call__ = {
            "partialmethod": partialmethod(execute, "bound"),
            "static": staticmethod(execute),
            "class": classmethod(execute),
        }.get(form, execute)

    target = {"function": execute, "partial": partial(Executor())}.get(form, Executor())
    with pytest.raises(TypeError, match="synchronous"):
        result = dispatch(target)
        if inspect.iscoroutine(result):  # Also clean up a regressed implementation.
            result.close()
    events = _failed_episode(tmp_path, "skipped")
    assert [e["payload"]["decision"] for e in events if e["phase"] == "governance"] == ["allow"]
    assert not any(e["phase"] == "act" for e in events)


@pytest.mark.parametrize("pause", [False, True])
def test_async_executor_preserves_veto_and_pause(dispatch, tmp_path, pause):
    async def execute(command):
        pytest.fail("blocked")

    ns.set(governance_pause_on_veto=pause)
    with pytest.raises(ns.NoesisVeto):
        dispatch(execute, goal="Danger operation: delete production database")
    trace, = tmp_path.rglob("events.jsonl")
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    assert not any(e["phase"] == "act" for e in events)
    assert any(e.get("event_type") == "run.checkpoint" for e in events) == pause
    assert (trace.parent / "final.json").exists() == (not pause)


def _assert_attempt_failed(root):
    events = _failed_episode(root, "error")
    candidate, = [e for e in events if e["phase"] == "action_candidate"]
    governance, = [e for e in events if e["phase"] == "governance"]
    assert governance["payload"]["decision"] == "allow"
    act, = [e for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    assert act["caused_by"] == governance["id"]
    assert act["payload"]["action_candidate_id"] == candidate["payload"]["action_candidate_id"]
    assert act["payload"]["result_status"] == act["payload"]["outcome"] == "error"
    assert "executor_ok" not in json.dumps(events)


def test_wrapper_append_then_awaitable_is_an_uncertain_attempt(dispatch, tmp_path):
    journal = tmp_path / "effects"

    class Pending:
        def __await__(self):
            pytest.fail("drove awaitable")

        def __str__(self):
            pytest.fail("formatted awaitable")

        __repr__ = __str__

        def cancel(self):
            pytest.fail("cancelled awaitable")

    def execute(command):
        with journal.open("a", encoding="utf-8") as stream:
            print(command, file=stream)
        return Pending()

    with pytest.raises(TypeError, match="awaitable.*effects"):
        dispatch(execute)
    assert journal.read_text().splitlines() == ["record"]
    _assert_attempt_failed(tmp_path)


def test_sync_wrapper_returning_coroutine_is_called_once(dispatch, tmp_path):
    created = []

    async def work(command):
        pytest.fail("entered coroutine")

    @wraps(work)
    def execute(command):
        created.append(work(command))
        return created[-1]

    try:
        with pytest.raises(TypeError, match="awaitable"):
            dispatch(execute)
        pending, = created
        assert inspect.getcoroutinestate(pending) == inspect.CORO_CLOSED
        _assert_attempt_failed(tmp_path)
    finally:
        for pending in created:
            pending.close()


def test_returned_task_remains_caller_owned(dispatch, tmp_path):
    async def scenario():
        gate = asyncio.Event()
        task = asyncio.create_task(gate.wait())
        await asyncio.sleep(0)
        with pytest.raises(TypeError, match="awaitable"):
            dispatch(lambda **kwargs: task)
        gate.set()
        assert await task

    asyncio.run(scenario())
    _assert_attempt_failed(tmp_path)


def test_sync_executor_uses_call_even_with_async_invoke(dispatch):
    class Executor:
        async def invoke(self, command):
            pytest.fail("graph entry point")

        def __call__(self, command):
            return command

    assert dispatch(Executor()) == "record"


def test_scheduled_coroutine_remains_caller_owned(dispatch, tmp_path):
    async def scenario():
        tasks = []

        async def work():
            return "caller result"

        def execute(command):
            coro = work()
            tasks.append(asyncio.create_task(coro))
            return coro

        with pytest.raises(TypeError, match="awaitable"):
            dispatch(execute)
        task, = tasks
        assert await task == "caller result"

    asyncio.run(scenario())
    _assert_attempt_failed(tmp_path)


def test_policy_failure_precedes_async_preflight(dispatch, tmp_path, monkeypatch):
    from noesis.usecases import action_gating

    async def execute(command):
        pytest.fail("dispatch after policy failure")

    def fail(**kwargs):
        raise RuntimeError("policy unavailable")

    monkeypatch.setattr(action_gating, "_evaluate_governance", fail)
    ns.set(governance_failure_policy="fail_closed")
    with pytest.raises(RuntimeError):
        dispatch(execute)
    events = _failed_episode(tmp_path, "skipped")
    assert not any(e["phase"] == "act" for e in events)
    assert any(e["phase"] == "governance" and e["payload"].get("error") for e in events)
