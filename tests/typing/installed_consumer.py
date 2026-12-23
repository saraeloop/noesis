"""Static checks only. Run against an installed noesis-core wheel."""

from typing import assert_type

import noesis as ns


def check_execution(task: str) -> None:
    episode = ns.run(task, seed=1, intuition=False)
    assert_type(episode, str)
    assert_type(ns.resume_run(episode, checkpoint_id="checkpoint"), str)

    # Strict mypy reports an unused ignore if the public argument type degrades to Any.
    ns.run(42)  # type: ignore[arg-type]
