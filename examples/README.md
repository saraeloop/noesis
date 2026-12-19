# Examples & Learning Path

Use these scenarios to introduce Noēsis concepts to engineers, operators, and stakeholders. Each folder keeps real code alongside the immutable artifacts stored under `.noesis/`.

## Quickstart

- `examples/demo.py` runs two tasks and prints summaries. Governance defaults to `off`, so both can succeed. Run `NOESIS_GOVERNANCE_MODE=enforce uv run python examples/demo.py` to see the second task vetoed. See [Artifacts](../docs/explanation/artifacts.mdx) for the files each run produces.
- `examples/artifacts/state_v1_example.json` – trimmed state snapshot used throughout the docs.

`examples/demo.py` sets `ns.set(runs_dir="./.noesis/episodes/demo")`. This custom workspace path normally places episodes under `.noesis/episodes/demo/.noesis/episodes/`. Default runs still land in `.noesis/episodes/ep_<ULID>/`.

## Governance & operations

- `examples/incident_triage/` – LangGraph-based incident loop with Gradio and Streamlit front-ends plus the `ProdGuardPolicy` governor.
- `examples/sql_guard/` – lightweight SQL adapter that shows how to veto destructive statements before the `act` phase.

## Memory & insight

The demo records episode memory in `state.json["memory"]` and metrics in `summary.json["insight"]["metrics"]`. It has no long-term memory provider by default. Look for a `memory` event with status `skipped` and reason `port_missing` in `events.jsonl`.

If you have a memory provider, register it on a runtime context and pass that context to the run. The provider must support `long_term_memory` to persist facts.

```python
import noesis as ns
from noesis import context

def run_with_memory(memory):
    ctx = context.create_runtime_context()
    ctx.register("memory", memory, api=memory.__api_version__)
    return ns.run("Summarize incident INC-1234", context=ctx)
```

See [Add a memory port](../docs/guides/add-memory-port.mdx) for a SQLite provider and a query example.

## Suggested flow for new contributors

1. Run `uv run python examples/demo.py`.
2. Open the emitted episode under the demo `runs_dir` (look for `ep_*/summary.json` and `state.json`).
3. Step up to `uv run python -m examples.incident_triage.gradio_app` to see governance + dashboards.
4. Call [`run_with_memory`](#memory--insight) with your provider and check the `memory` event for status `persisted`.
