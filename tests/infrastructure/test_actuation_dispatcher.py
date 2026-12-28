from __future__ import annotations

from contextlib import contextmanager
from functools import partial, partialmethod

import pytest

from noesis.infrastructure.actuation.dispatcher import invoke_executor, resolve_executor
from noesis.runtime.actuation_registry import get_actuation_registry


@contextmanager
def _preserve_registry():
    registry = get_actuation_registry()
    original_shell = registry.shell_executor
    original_adapter = registry.adapter_executor
    try:
        yield registry
    finally:
        registry.shell_executor = original_shell
        registry.adapter_executor = original_adapter


def test_resolve_executor_uses_configured_shell_executor() -> None:
    with _preserve_registry() as registry:
        registry.shell_executor = lambda **payload: {"seen": payload}
        dispatcher = resolve_executor("shell")

        result = dispatcher({"command": "echo ok"})

    assert result == {"seen": {"command": "echo ok"}}


def test_resolve_executor_requires_configured_executor() -> None:
    with _preserve_registry() as registry:
        registry.shell_executor = None

        with pytest.raises(ValueError, match="shell executor is not configured"):
            resolve_executor("shell")


def test_invoke_executor_falls_back_to_payload_argument() -> None:
    def payload_only(payload):
        return {"seen": payload}

    result = invoke_executor(payload_only, {"command": "echo ok"})

    assert result == {"seen": {"command": "echo ok"}}


def test_resolved_executor_does_not_retry_body_type_error() -> None:
    calls = []
    original = TypeError("inside executor")

    def executor(*args, **kwargs):
        calls.append((args, kwargs))
        raise original

    with _preserve_registry() as registry:
        registry.adapter_executor = executor
        with pytest.raises(TypeError) as error:
            resolve_executor("adapter")({"command": "record"})
    assert calls == [((), {"command": "record"})]
    assert error.value is original


def test_partial_callable_accepts_legacy_mapping() -> None:
    class Executor:
        def __call__(self, prefix, payload, /):
            return prefix, payload

    payload = {"command": "record"}
    assert invoke_executor(partial(Executor(), "bound"), payload) == ("bound", payload)


def test_keyword_priority_with_optional_positional_only_name() -> None:
    def executor(command="default", /, **kwargs):
        return command, kwargs

    assert invoke_executor(executor, {"command": "record"}) == ("default", {"command": "record"})


def test_opaque_executor_gets_only_keyword_attempt() -> None:
    calls = []

    def opaque(*args, **kwargs):
        calls.append((args, kwargs))
        raise TypeError("opaque body")

    opaque.__signature__ = "unavailable"
    with pytest.raises(TypeError, match="opaque body"):
        invoke_executor(opaque, {"command": "record"})
    assert calls == [((), {"command": "record"})]


def test_required_positional_only_name_still_needs_mapping() -> None:
    def executor(command, /, **kwargs):
        return command, kwargs

    assert invoke_executor(executor, {"command": "record"}) == ({"command": "record"}, {})


def test_partial_preserves_hidden_keyword_collision() -> None:
    def executor(command, payload=None, **kwargs):
        return command, payload, kwargs

    payload = {"command": "record"}
    assert invoke_executor(partial(executor, "bound"), payload) == ("bound", payload, {})


def test_partial_positional_only_allows_same_named_keyword() -> None:
    def executor(command, /, payload=None, **kwargs):
        return command, payload, kwargs

    payload = {"command": "record"}
    assert invoke_executor(partial(executor, "bound"), payload) == ("bound", None, payload)


def test_bound_receiver_preserves_hidden_keyword_collision() -> None:
    class Executor:
        def __call__(self, payload=None, **kwargs):
            return payload, kwargs

    payload = {"self": "record"}
    executor = Executor()
    assert invoke_executor(executor, payload) == (payload, {})
    assert invoke_executor(executor.__call__, payload) == (payload, {})


def test_inspection_never_compares_callable_to_other_objects() -> None:
    calls = []

    class Executor:
        def __call__(self, command):
            calls.append(command)
            return False

        __eq__ = __call__

    assert invoke_executor(Executor(), {"command": "record"}) is False
    assert calls == ["record"]


def test_partialmethod_preserves_hidden_keyword_collision() -> None:
    class Executor:
        def dispatch(self, command, payload=None, **kwargs):
            return command, payload, kwargs

        __call__ = partialmethod(dispatch, "bound")

    payload = {"command": "record"}
    assert invoke_executor(Executor(), payload) == ("bound", payload, {})


def test_dispatcher_rejects_awaitable_before_return() -> None:
    class Pending:
        def __await__(self):
            pytest.fail("drove awaitable")

    with pytest.raises(TypeError, match="awaitable"):
        invoke_executor(lambda payload: Pending(), {"command": "record"})


def test_executor_inspection_does_not_call_dynamic_attribute_handler() -> None:
    calls = []

    class Executor:
        def __call__(self, command):
            calls.append(command)
            return "ok"

        __getattr__ = __call__

    assert invoke_executor(Executor(), {"command": "record"}) == "ok"
    assert calls == ["record"]


def test_partial_subclass_can_override_an_async_target() -> None:
    async def work(command):
        pytest.fail("async entry")

    class Sync(partial):
        def __call__(self, command):
            return command

    assert invoke_executor(Sync(work), {"command": "record"}) == "record"


def test_partial_as_call_descriptor_respects_overrides_and_callable_targets() -> None:
    async def work(command):
        pytest.fail("async entry")

    class Sync(partial):
        def __call__(self, command):
            return command

    class Async(partial):
        async def __call__(self, command):
            pytest.fail("async override")

    class Handler:
        async def __call__(self, command):
            pytest.fail("async target")

    class Executor:
        __call__ = Sync(work)

    assert invoke_executor(Executor(), {"command": "record"}) == "record"
    for target in (Async(str), partial(Handler())):
        Executor.__call__ = target
        with pytest.raises(TypeError, match="require a synchronous executor"):
            invoke_executor(Executor(), {"command": "record"})
