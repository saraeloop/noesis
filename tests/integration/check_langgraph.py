"""Run with python -I in a clean installation, from the standalone quickstart."""

from __future__ import annotations

import json
import subprocess
import sys
import sysconfig
import unittest
from contextlib import chdir
from copy import deepcopy
from importlib.metadata import distribution, version
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import create_autospec, patch

import noesis as ns
from langgraph.graph.state import CompiledStateGraph

GUIDE = Path(__file__).resolve().parents[2] / "docs/guides/integrate-adapters.mdx"
QUICKSTART = Path.cwd()
TASK = "Process this request"


class LangGraphAcceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        dist = distribution("noesis-core")
        if not Path(ns.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()):
            raise AssertionError(f"Expected installed noesis-core, found {ns.__file__}")
        print(f"Python {sys.version.split()[0]}, noesis-core {dist.version}, LangGraph {version('langgraph')}")

    def test_guide(self) -> None:
        section = GUIDE.read_text().split("## LangGraph integration\n", 1)[1].split("\n## ", 1)[0]
        source = section.split("```python\n", 1)[1].split("\n```", 1)[0]
        calls: list[tuple[Any, Any]] = []
        invoke = CompiledStateGraph.invoke

        def observe(graph: CompiledStateGraph, payload: Any, **kwargs: Any) -> Any:
            # Delegate to the real graph and observe both sides of the boundary.
            initial = deepcopy(payload)
            result = invoke(graph, payload, **kwargs)
            calls.append((initial, deepcopy(result)))
            return result

        scope: dict[str, Any] = {}
        with TemporaryDirectory() as tmp, chdir(tmp):
            with patch.object(CompiledStateGraph, "invoke", observe):
                exec(compile(source, str(GUIDE), "exec"), scope)
            self.assertEqual(calls, [({"task": TASK}, {"result": "PROCESS THIS REQUEST"})])
            episode_id = scope["episode_id"]
            summary = ns.summary.read(episode_id)
            self.assertIs(summary["metrics"]["success"], True)
            self.assertEqual(summary["adapter_result"], "success")
            self.assertEqual(summary["outcome"], "success_unverified")
            events = list(ns.events.read(episode_id))
            actions = [
                e["payload"] for e in events
                if e["phase"] == "act" and not e["payload"].get("synthetic")
            ]
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0]["tool"], "adapter:LangGraphAdapter")
            self.assertEqual(actions[0]["input_excerpt"], TASK)
            self.assertEqual(actions[0]["result_status"], "ok")
            messages = [e["payload"]["message"] for e in events if e["phase"] == "terminate"]
            self.assertEqual(messages, [str(calls[0][1])])

            cli = Path(sysconfig.get_path("scripts")) / "noesis"
            report = json.loads(subprocess.check_output(
                [cli, "artifacts", "verify", episode_id, "--strict", "--json"], timeout=30
            ))
            self.assertEqual(report["status"], "ok", report)
            manifest = Path(report["manifest_path"])
            self.assertEqual(json.loads(manifest.read_text())["episode_id"], episode_id)
            checked = {f["name"] for f in report["files"] if f["status"] == "ok"}
            self.assertTrue({"events.jsonl", "state.json", "summary.json", "final.json"} <= checked)
            final = json.loads(manifest.with_name("final.json").read_text())
            self.assertEqual(final["episode_id"], episode_id)
            self.assertEqual(final["outcome"], "success")

    def test_quickstart_graph(self) -> None:
        # Import the copied tutorial only. Never start its provider-backed main().
        with patch.object(sys, "path", [str(QUICKSTART), *sys.path]):
            from tutorials.langgraph_episode import PlanActAgent, PlanOutput, build_langgraph_adapter

        agent = create_autospec(PlanActAgent, instance=True)
        agent.plan.return_value = PlanOutput(["uppercase"], [], "")
        agent.act.return_value = "PROCESS THIS REQUEST"
        result = build_langgraph_adapter(agent).invoke(TASK)
        agent.plan.assert_called_once_with(TASK)
        agent.act.assert_called_once_with(TASK, plan=["uppercase"])
        self.assertEqual(result, {"result": "PROCESS THIS REQUEST"})


if __name__ == "__main__":
    unittest.main()
