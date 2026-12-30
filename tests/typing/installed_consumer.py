"""Static checks only. Run against an installed noesis-core wheel."""

from typing import assert_type

import noesis as ns


def check_execution(task: str) -> None:
    episode = ns.run(task, seed=1, intuition=False)
    assert_type(episode, str)
    assert_type(ns.resume_run(episode, checkpoint_id="checkpoint"), str)

    # Strict mypy reports an unused ignore if the public argument type degrades to Any.
    ns.run(42)  # type: ignore[arg-type]


async def check_propagation(session: ns.NoesisSession, task: str, flag: bool) -> None:
    def graph(payload: str) -> str:
        return payload

    eid = ns.solve(task, using=graph, raise_on_error=flag)
    assert_type(eid, str)
    assert_type(await ns.solve_async(task, using=graph, raise_on_error=flag), str)
    assert_type(ns.resume_run(eid, checkpoint_id="checkpoint", using=graph, raise_on_error=flag), str)
    assert_type(session.solve(task=task, using=graph, raise_on_error=flag), str)
    assert_type(await session.solve_async(task=task, using=graph, raise_on_error=flag), str)
    assert_type(session.resume_run(eid, checkpoint_id="checkpoint", using=graph, raise_on_error=flag), str)
    ns.solve(task, using=graph, raise_on_error=1)  # type: ignore[arg-type]
