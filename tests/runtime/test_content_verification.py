"""A failed text read must not erase evidence of a completed invocation."""

import asyncio
import json

import pytest

import noesis as ns
from noesis.cli.terminal import summary_issues
from noesis.domain.verification import AssertionContext, FileContainsAssertion
from noesis.infrastructure.verification import FileSystemFileReader
from noesis.runtime.artifacts.verify import ManifestVerifier


@pytest.mark.parametrize("runner", ["sync", "async"])
@pytest.mark.parametrize("case", [
    "invalid", "truncated", "read_error", "missing", "valid", "mismatch", "adapter_error", "seal_error",
])
def test_content_check_after_effect(tmp_path, runner, case, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "input"
    if case == "valid":
        target.write_text("café", encoding="utf-8")
    elif case == "mismatch":
        target.write_text("cafe", encoding="utf-8")
    elif case != "missing":
        target.write_bytes("café".encode() + (b"\xe2\x82" if case == "truncated" else b"\xff"))
    if case == "read_error":
        def deny(self, path):
            raise PermissionError("denied")

        monkeypatch.setattr(FileSystemFileReader, "read_text", deny)

    journal = workspace / "journal"

    class Graph:
        def invoke(self, payload):
            with journal.open("a") as out:
                out.write("effect\n")
            if case == "adapter_error":
                raise RuntimeError("after append")
            return payload

        async def ainvoke(self, payload):
            return self.invoke(payload)

    store = tmp_path / "store"
    session = ns.create_session()
    session.configure(runs_dir=str(store), learn_home=str(tmp_path / "learn"),
                      planner_mode="minimal", governance_mode="off", learn_mode="off")

    def run():
        kw = dict(task="Inspect text", using=Graph(), workspace=workspace, intuition=False,
                  verify=[ns.file_contains("input", "café"), ns.file_exists("journal")])
        if runner == "async":
            return asyncio.run(session.solve_async(**kw))
        return session.solve(**kw)

    episodes = store / ".noesis" / "episodes"
    if case == "seal_error":
        def fail_seal(*args, **kwargs):
            raise RuntimeError("seal failed")

        monkeypatch.setattr("noesis.core.ManifestWriter.finalize", fail_seal)
        with pytest.raises(RuntimeError, match="seal failed"):
            run()
        ep, = episodes.glob("ep_*")
        assert not (ep / "final.json").exists() and not (ep / "manifest.json").exists()
    else:
        ep = episodes / run()
        assert ManifestVerifier(strict=True).verify_path(ep / "manifest.json").status == "ok"
        final = json.loads((ep / "final.json").read_text())
        expected = ("success", "verified") if case == "valid" else ("failed", "verified")
        if case == "adapter_error":
            expected = ("error", "not_applicable")
        assert (final["outcome"], final["verification_status"]) == expected

    assert journal.read_text().splitlines() == ["effect"]
    events = [json.loads(row) for row in (ep / "events.jsonl").read_text().splitlines()]
    act, = [e["payload"] for e in events if e["phase"] == "act" and not e["payload"].get("synthetic")]
    end, = [e["payload"] for e in events if e["phase"] == "terminate"]
    status = "error" if case == "adapter_error" else "ok"
    assert act["outcome"] == end["status"] == status
    assert json.loads((ep / "state.json").read_text())["outcomes"]["status"] == status

    summary = json.loads((ep / "summary.json").read_text())
    assert not summary_issues(summary)
    assert summary["adapter_result"] == ("error" if case == "adapter_error" else "success")
    outcome = "success" if case == "valid" else "goal_not_achieved"
    assert summary["outcome"] == ("error" if case == "adapter_error" else outcome)
    v = summary["verification"]
    assert v["provided"] and v["passed"] is (case == "valid")
    assert v["workspace_diff"]["added"] == ["journal"]
    check, later = v["assertions"]
    assert later["passed"] and check["target"] == "input"
    assert check["passed"] is (case == "valid")
    if case == "valid":
        assert check["reason"] is None
    elif case == "missing":
        assert check["reason"] == "file_not_found: input"
    elif case == "mismatch":
        assert check["reason"] == "substring_not_found"
    elif case == "read_error":
        assert check["reason"] == "file_read_error: denied"
    else:
        assert check["reason"] == "file_read_error: text decoding failed"

    process = store / ".noesis" / "processes" / (summary["process"]["id"] + ".json")
    record = json.loads(process.read_text())
    assert record["active_run_id"] is None and record["last_run_outcome"] == summary["outcome"]
    assert record["status"] == ("error" if case in ("adapter_error", "seal_error") else "idle")


def test_unrelated_reader_errors_propagate():
    class Reader:
        def read_text(self, path):
            raise ValueError("outside workspace")

    with pytest.raises(ValueError, match="outside workspace"):
        FileContainsAssertion("input", "test").evaluate(AssertionContext(file_reader=Reader()))
