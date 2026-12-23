<div align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/saraeloop/noesis/main/docs/images/noesis-logo-white.png">
    <img src="https://raw.githubusercontent.com/saraeloop/noesis/main/docs/images/noesis-logo-black.png" width="275" alt="">
  </picture>
  <h1>Noēsis (νόησις)</h1>
  <p><em>Understanding, made observable.</em></p>

[![PyPI noesis-core](https://img.shields.io/badge/PyPI-noesis--core-2563eb)](https://pypi.org/project/noesis-core/)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-2563eb)](https://www.python.org/downloads/)
[![License Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-475569)](https://github.com/saraeloop/noesis/blob/main/LICENSE)
[![Documentation](https://img.shields.io/badge/Docs-main-475569)](https://docs.noesis.systems/)
[![Ask DeepWiki](https://img.shields.io/badge/DeepWiki-Ask-475569)](https://deepwiki.com/saraeloop/noesis)

</div>

**Noēsis is a lightweight cognitive control layer for agent workflows.**

When an agent stops, did a policy block the action, did a tool fail, or did the agent finish its work? With governance enabled, the Noēsis Python runtime checks the plan before execution and links the decision to the outcome. Inspect the trace in Python or replay saved runs from the terminal.

> [!NOTE]
> Noēsis is under active, research-driven development. Its architecture, public APIs, and integrations continue to evolve. Releases follow Semantic Versioning and are automatically published to PyPI after passing engineering verification. Experimental capabilities and known limitations are explicitly documented.

## Quickstart

Install **`noesis-core`**, import **`noesis`**, and run the **`noesis`** CLI. This local demo uses Python 3.11+ and needs **no model or API key**.

In a uv project, run the command below. Starting in an empty directory? Run `uv init --bare` first.

```bash
uv add noesis-core
```

Prefer pip? Use `pip install noesis-core` and omit `uv run` from the commands below.

Noēsis stores episodes, process records and indexes in `./.noesis/` and coordination locks in `./.noesis-locks/`. To move both, set `runs_dir` (`NOESIS_RUNS_DIR`) to a path such as `/work/demo/.noesis/episodes`.

Learning defaults to `record`. Configuration and runs without proposals leave `~/.noesis/state` untouched. To store policy snapshots in the project, set `learn_home` with `export NOESIS_LEARN_HOME="$PWD/.noesis-ci/state"`. See [storage configuration](https://docs.noesis.systems/reference/configuration#storage-before-first-use).

For a first local episode, run these commands.

```bash
uv run noesis run "Draft release notes"
uv run noesis ps --limit 1
```

To see how a veto works, save this as `demo.py`. The word `DANGER` deliberately triggers a built-in policy rule.

```python
import noesis as ns

ns.set(planner_mode="meta")
ns.set(governance_mode="enforce", governance_pause_on_veto=False)
episode_id = ns.run("Review a synthetic incident report marked DANGER", intuition=False)
print(episode_id)
```

Run it once, then inspect and verify the same episode.

```bash
episode=$(uv run python demo.py)
echo "$episode"
uv run noesis view "$episode" --fail-on-invalid
uv run noesis artifacts verify "$episode" --strict
```

**Expect a veto and a successful integrity check.** The enforced veto ends the episode before any `act` event. Look for a governance decision with `enforced=true`, a vetoed termination and a vetoed `final.json`. Strict viewing checks event structure and execution consistency. Manifest verification compares stored files to a local inventory. The host must protect that inventory.

## How it works

Noēsis groups the evidence for one run into an **episode**. `ns.run()` uses the built-in workflow. To run your own graph, pass it to `ns.solve()` through `using=`.

The demo uses **meta** mode. Set `governance_mode="enforce"` to block vetoed actions. A veto stops the proposed work. The trace captures structured decisions and observed actions. It cannot reveal a model’s private reasoning or activity outside the runtime.

[![The Noēsis runtime records episode evidence and mediates side effects. Terminal runs have a final record and manifest. Paused runs keep a checkpoint.](https://raw.githubusercontent.com/saraeloop/noesis/main/docs/diagrams/runtime.png)](https://github.com/saraeloop/noesis/blob/main/docs/diagrams/runtime.mmd)

Noēsis stores episodes in `.noesis/episodes/<episode_id>/` by default. Terminal runs include `final.json`. Paused runs keep a checkpoint until continuation.

| Question | Evidence in this example |
| --- | --- |
| Which rule intervened? | Find `rules.veto.danger` in the governance decision in `events.jsonl`. |
| What was executed? | In `state.json`, `outcomes.actions` is empty and `outcomes.status` is `vetoed`. |
| Do the saved files match the run’s manifest? | `manifest.json` lists files, sizes and SHA-256 digests. |

### Before automating a workflow

An episode ID identifies an attempt. The run may have paused, failed or been vetoed. Check the trace and terminal evidence before treating it as successful, and verify external changes at their destination.

Use a synchronous adapter for `ns.solve` and adapter continuation. For a fresh async run, use `await ns.solve_async(...)`. The host must serialize decisions and resumes for each episode across workers. If a worker fails during dispatch, [check the external effect before any retry](https://docs.noesis.systems/guides/human-in-the-loop#recover-from-uncertain-dispatch).

### Evaluating a policy

A policy can behave exactly as written and still block a harmless request. To test the distinction, first check the veto in the saved episode.

<details>
<summary>Check the original veto and its event links in Python</summary>

Run this in the same shell while `$episode` still holds the vetoed run’s ID.

```bash
uv run python - "$episode" <<'PY'
import json
import sys
from pathlib import Path

import noesis as ns

episode = sys.argv[1]
events = list(ns.events.read(episode))
(decision,) = [event for event in events if event["phase"] == "governance"]
assert decision["payload"]["rule_id"] == "rules.veto.danger"
assert decision["payload"]["decision"] == "veto"
acts = [event for event in events if event["phase"] == "act"]
assert decision["payload"]["enforced"] and not acts
root = Path(ns.paths(episode)["dir"])

state = json.loads((root / "state.json").read_text())
assert state["outcomes"]["status"] == "vetoed"
assert state["outcomes"]["actions"] == []
print("Verified the veto and empty action history.")
PY
```

</details>

For a control, remove `marked DANGER` from `demo.py` and run it again. The same harmless request now passes the rule. Keep both episode IDs and compare decisions and outcomes before aggregating success rates.

For **replay**, `noesis diagnostics replay` compares two saved episode directories without executing the workflow again. Fresh IDs or timings can produce drift even when the policy decisions agree. Use assertions on specific fields to test behavior.

## Guides and examples

| Goal | Start here |
| --- | --- |
| Integrate a workflow | [Adapters](https://docs.noesis.systems/guides/integrate-adapters) · [Human approval](https://docs.noesis.systems/guides/human-in-the-loop) · [Examples](https://github.com/saraeloop/noesis/blob/main/examples/README.md) |
| Design an evaluation | [Event reference](https://docs.noesis.systems/reference/events) · [Artifacts](https://docs.noesis.systems/explanation/artifacts) · [Determinism and replay](https://docs.noesis.systems/explanation/determinism) |

## Contributing and support

[Report a bug](https://github.com/saraeloop/noesis/issues) with the package version, a minimal synthetic task, and the outcome you expected. Review traces for sensitive inputs before sharing them. Follow the [contribution guide](https://github.com/saraeloop/noesis/blob/main/CONTRIBUTING.md) for local checks and the [security policy](https://github.com/saraeloop/noesis/blob/main/SECURITY.md) for private reports.

[Apache License 2.0](https://github.com/saraeloop/noesis/blob/main/LICENSE) · Copyright 2026 Sara Loera
