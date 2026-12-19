<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/saraeloop/noesis/main/docs/images/noesis-logo-white.png">
    <img src="https://raw.githubusercontent.com/saraeloop/noesis/main/docs/images/noesis-logo-black.png" width="275" alt="Noēsis (νόησις)">
  </picture>
  <p><em>Understanding, made observable.</em></p>

[![PyPI noesis-core](https://img.shields.io/badge/PyPI-noesis--core-2563eb)](https://pypi.org/project/noesis-core/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-2563eb)](https://www.python.org/downloads/)
[![License Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-475569)](LICENSE)
[![Documentation](https://img.shields.io/badge/Docs-main-475569)](https://docs.noesis.systems/)

[Quickstart](#quickstart) · [How it works](#how-it-works) · [Existing users](#existing-users) · [Guides and examples](#guides-and-examples) · [Contributing](#contributing-and-support)

</div>

**Noēsis is a lightweight cognitive control layer for agent workflows.**

When an agent stops, did a policy block the action, did a tool fail, or did the agent finish its work? With governance enabled, the Noēsis Python runtime checks the plan before execution and links the decision to the outcome. Inspect the trace in Python or replay saved runs from the terminal.

## Quickstart

Start in an empty directory with Python 3.11+ and Bash or Zsh. This local example uses a synthetic task and needs **no model or API key**.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install noesis-core
```

Save this as `demo.py`. The word `DANGER` deliberately triggers a built-in policy rule.

```python
import noesis as ns

ns.set(planner_mode="meta")
episode_id = ns.run("Review a synthetic incident report marked DANGER", intuition=False)
print(episode_id)
```

Run it once, then inspect and verify the same episode.

```bash
episode=$(python demo.py)
echo "$episode"
noesis view "$episode" --fail-on-invalid
noesis artifacts verify "runs/$episode" --strict
```

**Expect a veto and a successful integrity check.** The timeline includes these rows, with timing columns omitted.

```text
governance governance.rules     veto · rules.veto.danger · Task flagged as dangerous
direction  governance.rules     blocked · veto · governance:veto
act        adapter:core.minimal blocked · adapter:core.minimal · rules.veto.danger
terminate  system               Task flagged as dangerous
```

The trace contains **one `act` event and zero executed actions**. The event records a blocked attempt. The verifier reports `ok` because the files match their manifest, even though the task was vetoed.

> In 1.0.0, the viewer labels the intuition setting as `planner_mode`. The header shows `off` because the example disables intuition. The Governance section shows which rule ran.

## How it works

Noēsis groups the evidence for one run into an **episode**. `ns.run()` uses the built-in workflow. To run your own graph, pass it to `ns.solve()` through `using=`.

In **meta** mode, the runtime checks the plan before execution. A veto stops the proposed work. The trace captures structured decisions and observed actions. It cannot reveal a model’s private reasoning or activity outside the runtime.

```mermaid
flowchart TD
    A["Your agent / graph / workflow"] --> B["Noēsis runtime"]
    B --> C["events.jsonl<br/>summary.json<br/>state.json<br/>manifest.json"]
    B -.->|main| F["final.json"]
    B --> H["Governed side effects"]
    B -.->|main| I["Interrupt / checkpoint / resume"]
```

The dotted arrows mark features on the development branch (`main`). The 1.0.0 veto example writes the four core files plus `learn.jsonl` under `runs/$episode/`.

| Question | Evidence |
| --- | --- |
| Which rule intervened? | In `events.jsonl`, follow `caused_by` from the blocked action through the direction event to `rules.veto.danger`. |
| What was executed? | In `state.json`, `outcomes.actions` is empty and `outcomes.status` is `vetoed`. |
| What did the metrics count? | In `summary.json`, `metrics.act_count` is `1` and `metrics.success` is `false`. |
| What change did the runtime propose? | `learn.jsonl` records a threshold adjustment and the evidence behind it. |
| Do the saved files match the run’s manifest? | `manifest.json` lists the other four files, their sizes, and their SHA-256 digests. |

### Evaluating a policy

A policy can behave exactly as written and still block a harmless request. To test the distinction, first check the veto in the saved episode.

<details>
<summary>Check the original veto and its event links in Python</summary>

Run this in the same shell while `$episode` still holds the vetoed run’s ID.

```bash
python - "$episode" <<'PY'
import json
import sys
from pathlib import Path

import noesis as ns

episode = sys.argv[1]
events = list(ns.events.read(episode))
by_id = {event["id"]: event for event in events if event.get("id")}
(act,) = [event for event in events if event["phase"] == "act"]
direction = by_id[act["caused_by"]]
decision = by_id[direction["caused_by"]]

assert decision["phase"] == "governance"
assert decision["payload"]["rule_id"] == "rules.veto.danger"
assert decision["payload"]["decision"] == "veto"
assert direction["phase"] == "direction"
assert act["payload"]["outcome"] == "blocked"

state = json.loads((Path("runs") / episode / "state.json").read_text())
assert state["outcomes"]["status"] == "vetoed"
assert state["outcomes"]["actions"] == []
print("Verified the veto and its link to the blocked action.")
PY
```

</details>

For a control, remove `marked DANGER` from `demo.py` and run it again. The same harmless request now passes the rule. Keep both episode IDs and compare decisions and outcomes before aggregating success rates.

For **replay**, `noesis diagnostics replay` compares two saved episode directories without executing the workflow again. Version 1.0.0 compares summaries byte for byte and normalizes selected fields in the state, manifest, and events. Fresh IDs or timings can produce drift even when the policy decisions agree. Use assertions on specific fields to test behavior.

## Existing users

Install **`noesis-core`** from PyPI. The Python import is **`noesis`** and the CLI command is **`noesis`**. If you already run a source checkout, evaluate the wheel in a separate environment outside the repository. Check which package and module your shell is using before changing a working setup.

```bash
python -m pip show noesis-core
python -c "import noesis; print(noesis.__file__)"
noesis version
```

| Version | Where to look |
| --- | --- |
| [PyPI 1.0.0](https://pypi.org/project/noesis-core/1.0.0/) | The [release source](https://github.com/saraeloop/noesis/tree/8d604e57bbc9335f49c62b39b8b481969b70cadf) uses `runs/<episode_id>/` by default. The veto in this example is terminal. |
| [Development branch](https://github.com/saraeloop/noesis/tree/main) | The [current docs](https://docs.noesis.systems/) describe `.noesis/episodes/<episode_id>/` and a `final.json` marker for terminal runs. Same-run approval requires an integration that prepares a tool invocation and persists the review decision. |

The [Go terminal interface](noesis-tui/README.md) builds separately. The Python wheel includes `noesis view`.

Plans for 1.0.1 are provisional. Check [PyPI](https://pypi.org/project/noesis-core/) for published versions.

## Guides and examples

| Goal | Start here |
| --- | --- |
| Explore the 1.0.0 release | [Demo](https://github.com/saraeloop/noesis/blob/8d604e57bbc9335f49c62b39b8b481969b70cadf/examples/demo.py) · [Planner modes and governance](https://github.com/saraeloop/noesis/blob/8d604e57bbc9335f49c62b39b8b481969b70cadf/docs/app/guides/governance/page.mdx) · [CLI reference](https://github.com/saraeloop/noesis/blob/8d604e57bbc9335f49c62b39b8b481969b70cadf/docs/app/reference/cli/page.mdx) |
| Integrate a workflow on `main` | [Adapters](https://docs.noesis.systems/guides/integrate-adapters) · [Human approval](https://docs.noesis.systems/guides/human-in-the-loop) · [Examples](examples/README.md) |
| Design an evaluation on `main` | [Event reference](https://docs.noesis.systems/reference/events) · [Artifacts](https://docs.noesis.systems/explanation/artifacts) · [Determinism and replay](https://docs.noesis.systems/explanation/determinism) |

## Contributing and support

[Report a bug](https://github.com/saraeloop/noesis/issues) with the package version, a minimal synthetic task, and the outcome you expected. Review traces for sensitive inputs before sharing them. Follow the [contribution guide](CONTRIBUTING.md) for local checks and the [security policy](SECURITY.md) for private reports.

[Apache License 2.0](LICENSE) · Copyright 2026 Sara Loera
