"""Select the call shape for a registered executor before dispatch."""

from __future__ import annotations

from functools import partial, partialmethod
import inspect
from typing import Any, Callable, Mapping


def _binding_context(
    executor: Callable[..., Any],
) -> tuple[inspect.Signature, tuple[Any, ...], dict[str, Any]]:
    # A reduced signature can hide a bound parameter that conflicts with a
    # payload keyword, especially when the target also accepts **kwargs.
    args: tuple[Any, ...] = ()
    defaults: dict[str, Any] = {}
    while type(executor) is partial:
        args = executor.args + args
        defaults = {**executor.keywords, **defaults}
        executor = executor.func

    if inspect.ismethod(executor):
        return inspect.signature(executor.__func__), (executor.__self__, *args), defaults

    # Inspect the Python method statically. On 3.11 signature(instance)
    # can call user-defined equality while checking for built-in types.
    call = inspect.getattr_static(type(executor), "__call__")
    if isinstance(call, partialmethod):
        args = call.args + args
        defaults = {**call.keywords, **defaults}
        call = call.func
    if isinstance(call, staticmethod):
        return inspect.signature(call.__func__), args, defaults
    if isinstance(call, classmethod):
        return inspect.signature(call.__func__), (type(executor), *args), defaults
    if inspect.isfunction(call):
        declared = inspect.getattr_static(executor, "__signature__", None)
        if isinstance(declared, inspect.Signature):
            return declared, args, defaults
        return inspect.signature(call), (executor, *args), defaults
    return inspect.signature(executor), args, defaults


def prepare_executor_call(
    executor: Callable[..., Any], payload: Mapping[str, Any]
) -> Callable[[], Any]:
    """Prefer keywords, using a positional mapping only on a proven binding mismatch."""
    keywords = dict(payload)
    try:
        sig, args, defaults = _binding_context(executor)
    except (TypeError, ValueError):
        # Opaque executors get the historical first attempt only.
        return lambda: executor(**keywords)

    # Python 3.11 bind() can mistake a **kwargs key for a positional-only
    # parameter. Ignore such keys just for binding, never for execution.
    check = {**defaults, **keywords}
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
        for p in sig.parameters.values():
            if p.kind is inspect.Parameter.POSITIONAL_ONLY:
                check.pop(p.name, None)
                defaults.pop(p.name, None)

    try:
        sig.bind(*args, **check)
    except TypeError:
        try:
            sig.bind(*args, payload, **defaults)
        except TypeError as exc:
            raise TypeError("Executor must accept payload keywords or one positional mapping") from exc
        return lambda: executor(payload)
    return lambda: executor(**keywords)
