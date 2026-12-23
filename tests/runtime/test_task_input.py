"""Task validation must precede default session setup and episode allocation."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import noesis as ns
from noesis.runtime import config_provider
from noesis.runtime.session import DefaultSessionProvider


@pytest.mark.parametrize("entry", ["run", "solve", "solve_async"])
@pytest.mark.parametrize("explicit_context", [False, True])
@pytest.mark.parametrize("task", [42, None, False, 0, b"hello", [], {}])
def test_non_string_task_has_no_effects(
    entry: str, explicit_context: bool, task: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("NOESIS_RUNS_DIR", str(tmp_path / "runs"))
    monkeypatch.setenv("NOESIS_LEARN_HOME", str(tmp_path / "learn"))
    # Start with a cold default session even if a previous test opened one.
    monkeypatch.setattr(ns, "_SESSION_PROVIDER", DefaultSessionProvider())
    monkeypatch.setattr(config_provider, "_CONTEXT", None)
    context = ns.context.create_runtime_context() if explicit_context else None
    before = set(tmp_path.rglob("*"))

    def adapter(_: str) -> None:
        pytest.fail("invalid task reached the adapter")

    with pytest.raises(TypeError, match="^task must be a string$"):
        if entry == "run":
            ns.run(task, context=context)
        elif entry == "solve":
            ns.solve(task, using=adapter, context=context)
        else:
            asyncio.run(ns.solve_async(task, using=adapter, context=context))

    assert set(tmp_path.rglob("*")) == before


def test_string_spec_mock_is_not_a_task(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    monkeypatch.setattr(ns, "_current_session", lambda: pytest.fail("opened a session"))
    with pytest.raises(TypeError, match="^task must be a string$"):
        ns.run(Mock(spec=str))
