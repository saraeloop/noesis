"""Public delivery of live graph errors, including the installed wheel."""

import asyncio
from contextlib import contextmanager
import inspect
import json
import sys
from pathlib import Path
import traceback

import pytest

import noesis as ns
import noesis.core as core


@pytest.fixture
def session(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    s = ns.create_session()
    s.configure(
        runs_dir=str(tmp_path / "store"), learn_home=str(tmp_path / "learn"),
        governance_mode="enforce", governance_pause_on_veto=True,
    )
    with ns.session_provider().use(s):
        yield s


def execute(session, graph, *, route="scoped", asynchronous=False, task="inspect", **kw):
    target = session if route == "session" else ns
    if route == "explicit":
        kw["context"] = session.context
    solve = target.solve_async if asynchronous else target.solve
    result = solve(task=task, using=graph, intuition=False, **kw)
    return asyncio.run(result) if asynchronous else result


def failed(eid):
    summary = ns.summary.read(eid)
    assert summary["outcome"] == summary["adapter_result"] == "error"
    assert "exception" not in summary and "exception_type" not in summary
    root = Path(ns.paths(eid)["dir"])
    assert json.loads((root / "final.json").read_text())["outcome"] == "error"
    assert "final.json" in (root / "manifest.json").read_text()
    events = list(ns.events.read(eid))
    act, = [e["payload"] for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    assert act["outcome"] == "error"
    assert sum(e["phase"] == "terminate" for e in events) == 1
    return act


@pytest.mark.parametrize("route", ["session", "explicit", "scoped"])
@pytest.mark.parametrize("kind", ["sync", "async-call", "await"])
def test_original_exception_after_failure_evidence_and_release(session, route, kind, monkeypatch):
    error = TypeError("body")
    error.add_note("local only")
    cause = LookupError("original cause")
    journal = Path("journal")
    ownership = []
    admit = core.admit_episode

    @contextmanager
    def observe(*args, **kwargs):
        with admit(*args, **kwargs) as directory:
            ownership.append(directory.name)
            yield directory
            assert (directory / "manifest.json").exists()
        ownership.append("released")

    monkeypatch.setattr(core, "admit_episode", observe)

    def effect(task):
        with journal.open("a") as stream:
            stream.write(task + "\n")
        raise error from cause

    async def delayed(task):
        await asyncio.sleep(0)
        effect(task)

    class Graph:
        def invoke(self, payload):
            return (delayed if kind == "await" else effect)(payload)

        def run(self, task):
            pytest.fail("retried via run")

        def __call__(self, task):
            pytest.fail("retried via callable")

    with pytest.raises(TypeError) as caught:
        execute(session, Graph(), route=route, asynchronous=kind != "sync", raise_on_error=True)
    assert caught.value is error and error.__cause__ is cause
    assert vars(error) == {"__notes__": ["local only"]}
    assert "effect" in {frame.name for frame in traceback.extract_tb(error.__traceback__)}
    eid, released = ownership
    assert released == "released"
    with session._lock.scoped():
        failed(eid)
    assert journal.read_text() == "inspect\n"


@pytest.mark.parametrize("entry", ["solve", "solve_async", "resume_run"])
@pytest.mark.parametrize("direct", [False, True])
def test_exact_boolean_before_admission(session, tmp_path, entry, direct):
    method = getattr(session if direct else ns, entry)
    flag = inspect.signature(method).parameters["raise_on_error"]
    assert flag.default is False and flag.kind is inspect.Parameter.KEYWORD_ONLY
    for bad in [0, 1, None, "true"]:
        with pytest.raises(TypeError, match="raise_on_error must be a bool"):
            if entry == "resume_run":
                method("missing", checkpoint_id="missing", raise_on_error=bad)
            else:
                result = method(task="inspect", using=lambda: pytest.fail("factory"), raise_on_error=bad)
                if entry == "solve_async":
                    asyncio.run(result)
    assert not list(tmp_path.rglob("events.jsonl"))


@pytest.mark.parametrize("route", ["session", "explicit", "scoped"])
@pytest.mark.parametrize("enabled", [False, True])
def test_pause_and_resume_use_only_current_choice(session, route, enabled):
    calls = []
    error = ValueError("failed after resume")

    def graph(task):
        calls.append(task)
        raise error

    eid = execute(session, graph, route=route, task="danger", raise_on_error=not enabled)
    checkpoint, = [e for e in ns.events.read(eid) if e.get("event_type") == "run.checkpoint"]
    assert not calls and not (Path(ns.paths(eid)["dir"]) / "final.json").exists()
    session.configure(governance_mode="audit")
    kwargs = {"context": session.context} if route == "explicit" else {}
    resume = session.resume_run if route == "session" else ns.resume_run
    kwargs.update(checkpoint_id=checkpoint["payload"]["checkpoint_id"], using=graph)
    if enabled:
        with pytest.raises(ValueError) as caught:
            resume(eid, raise_on_error=True, **kwargs)
        assert caught.value is error
    else:
        assert resume(eid, **kwargs) == eid
    assert calls == ["danger"]
    failed(eid)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_default_and_disabled_return_ids(session, asynchronous):
    def fail(task):
        raise RuntimeError("task failed")

    for options in [{}, {"raise_on_error": False}]:
        failed(execute(session, fail, asynchronous=asynchronous, **options))
    eid = execute(session, str.upper, asynchronous=asynchronous, raise_on_error=True)
    assert ns.summary.read(eid)["adapter_result"] == "success"


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("phase", ["act", "summary", "manifest", "release", "chained"])
def test_lifecycle_error_wins(session, monkeypatch, asynchronous, phase, tmp_path):
    invocation = ValueError("task")
    lifecycle = OSError("storage")
    original_cause = LookupError("disk")
    calls = []

    def fail(task):
        calls.append(task)
        raise invocation

    def broken(*args, **kwargs):
        if phase == "chained":
            raise lifecycle from original_cause
        raise lifecycle

    if phase == "act":
        monkeypatch.setattr(core.RuntimeEventBus, "emit_action", broken)
    elif phase == "release":
        lock = session._lock.scoped

        @contextmanager
        def release(**kw):
            with lock(**kw):
                yield
            broken()

        monkeypatch.setattr(session._lock, "scoped", release)
    else:
        monkeypatch.setattr(core, "_finalize_summary" if phase == "summary" else "_finalize_manifest", broken)
    with pytest.raises(OSError) as caught:
        execute(session, fail, asynchronous=asynchronous, raise_on_error=True)
    assert caught.value is lifecycle
    assert lifecycle.__cause__ is (original_cause if phase == "chained" else invocation)
    assert calls == ["inspect"]
    if phase == "manifest":
        assert not list(tmp_path.rglob("final.json"))
    if phase == "release":
        assert len(list(tmp_path.rglob("final.json"))) == 1


@pytest.mark.parametrize("asynchronous", [False, True])
def test_only_invocation_or_await_qualifies(session, asynchronous):
    class Result:
        def __str__(self):
            raise ValueError("rendering")

    class Mapping:
        def __noesis_direction_mapper__(self, task, *, direction):
            raise ValueError("mapping")

        def invoke(self, payload):
            pytest.fail("unexpected call")

    class Entry:
        @property
        def run(self):
            raise ValueError("selection")

        def __call__(self, task):
            pytest.fail("unexpected fallback")

    for graph in (lambda task: Result(), Mapping(), Entry()):
        eid = execute(session, graph, asynchronous=asynchronous, raise_on_error=True)
        assert ns.summary.read(eid)["adapter_result"] == "error"
    with pytest.raises(TypeError):
        execute(session, lambda task, extra: None, asynchronous=asynchronous, raise_on_error=True)


def test_sync_awaitable_and_cancellation(session):
    async def cancel(task):
        raise asyncio.CancelledError()

    failed(execute(session, lambda task: cancel(task), raise_on_error=True))
    with pytest.raises(asyncio.CancelledError):
        execute(session, cancel, asynchronous=True, raise_on_error=True)
    with session._lock.scoped():
        pass


def test_veto_and_failed_verification_are_not_invocation_errors(session, tmp_path):
    session.configure(governance_pause_on_veto=False)
    eid = execute(session, lambda task: pytest.fail("vetoed"), task="danger", raise_on_error=True)
    assert ns.summary.read(eid)["adapter_result"] == "skipped"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    eid = execute(session, lambda task: "done", workspace=workspace,
                  verify=ns.file_exists("missing"), raise_on_error=True)
    assert ns.summary.read(eid)["verification"]["passed"] is False


@pytest.mark.parametrize("kind", ["sync", "await", "stop"])
def test_host_handler_preserves_graph_context(session, kind):
    inner = LookupError("inner")
    body = StopIteration("body") if kind == "stop" else ValueError("body")

    def graph(task):
        try:
            raise inner
        except LookupError:
            raise body

    async def delayed(task):
        await asyncio.sleep(0)
        graph(task)

    async def host():
        try:
            raise EOFError("outer")
        except EOFError:
            with pytest.raises(type(body)) as caught:
                if kind == "await":
                    await ns.solve_async("inspect", using=delayed, raise_on_error=True)
                else:
                    ns.solve("inspect", using=graph, raise_on_error=True)
            assert caught.value is body and body.__context__ is inner
            assert "graph" in {frame.name for frame in traceback.extract_tb(body.__traceback__)}

    asyncio.run(host())


def test_existing_handler_and_custom_lifecycle_exception(session, monkeypatch):
    class StorageError(OSError):
        def __getattribute__(self, name):
            if name == "__cause__":
                raise RuntimeError("custom accessor")
            return super().__getattribute__(name)

    storage = StorageError("storage")
    task = RuntimeError("task")
    host = LookupError("host")

    def fail(payload):
        raise task

    def broken(**kwargs):
        raise storage

    monkeypatch.setattr(core, "_finalize_summary", broken)
    try:
        raise host
    except LookupError:
        with pytest.raises(StorageError) as caught:
            execute(session, fail, raise_on_error=True)
        assert caught.value is storage and storage.__context__ is host
        assert BaseException.__cause__.__get__(storage) is task


def test_selected_entry_can_change_during_dispatch(session):
    error = ValueError("task")

    class Graph:
        def __call__(self, payload):
            del Graph.__call__
            raise error

    with pytest.raises(ValueError) as caught:
        execute(session, Graph(), raise_on_error=True)
    assert caught.value is error


def test_direction_handoff_on_failed_run_entry(session):
    class Review(ns.DirectedIntuition):
        def advise(self, state):
            return self.hint(advice="inspect")

    class Agent:
        def __noesis_input_mapper__(self, task):
            pytest.fail("unexpected fallback")

        def __noesis_direction_mapper__(self, task, *, direction):
            mapped.append(direction)
            return direction

        def run(self, payload):
            assert payload is mapped[0]
            raise error

        def __call__(self, payload):
            pytest.fail("unexpected callable")

    session.configure(planner_mode="meta")
    error = RuntimeError("failed")
    mapped = []
    with pytest.raises(RuntimeError) as caught:
        ns.solve("inspect", using=Agent(), intuition=Review(), raise_on_error=True)
    assert caught.value is error and len(mapped) == 1 and mapped[0] is not None
    eid, = [p.parent.name for p in Path("store").rglob("final.json")]
    assert failed(eid)["x-direction-handoff"]["offered"] is True


def test_prepared_continuation_stays_paused_without_authority(session, tmp_path):
    from noesis import approvals

    target = tmp_path / "target"
    eid = approvals.prepare_subprocess("Write", argv=[sys.executable, "-c", "pass"], target=target)
    review = approvals.pending_review(eid)
    events = list(ns.events.read(eid))
    assert ns.resume_run(eid, checkpoint_id=review["checkpoint_id"], raise_on_error=True) == eid
    assert list(ns.events.read(eid)) == events and not target.exists()
    assert approvals.pending_review(eid) == review


def test_disabled_does_not_attach_invocation_to_finalization_failure(session, monkeypatch):
    def broken(**kw):
        raise OSError("summary")

    def fail(task):
        raise RuntimeError("task")

    monkeypatch.setattr(core, "_finalize_summary", broken)
    with pytest.raises(OSError) as caught:
        execute(session, fail, raise_on_error=False)
    assert caught.value.__cause__ is caught.value.__context__ is None


def test_recovered_recording_failure_keeps_its_own_context(session, monkeypatch):
    task = ValueError("task")
    disk = LookupError("disk")
    storage = OSError("storage")

    def fail(payload):
        raise task

    def broken(*args, **kwargs):
        try:
            raise disk
        except LookupError:
            raise storage

    monkeypatch.setattr(core.RuntimeEventBus, "emit_action", broken)
    try:
        raise EOFError("host")
    except EOFError:
        with pytest.raises(OSError) as caught:
            execute(session, fail, raise_on_error=True)
        assert caught.value is storage and storage.__cause__ is task
        assert storage.__context__ is disk
