"""Bounded public API schedules for #250. Also run from an installed wheel."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
from threading import Event
import time

import pytest

import noesis as ns
from noesis import approvals
from noesis.domain.run_lifecycle import RunLifecycleError, RunSealedError

# The child writes its own PID outside the episode. Keep the target absent
# until the contender finishes or enters a second child, so preflight is live.
CHILD = """
import os, sys, time
from pathlib import Path

pid = str(os.getpid())
Path("entered." + pid).touch()
deadline = time.monotonic() + 25
while not (Path("release").exists() or Path("release." + pid).exists()):
    if time.monotonic() >= deadline:
        raise SystemExit(42)
    time.sleep(0.01)
with open(sys.argv[-1], "ab", buffering=0) as target:
    line = (pid + "\\n").encode()
    if target.write(line) != len(line):
        raise SystemExit(43)
    os.fsync(target.fileno())
Path("done." + pid).touch()
"""


def wait_until(ready):
    deadline = time.monotonic() + 10
    while not ready():
        if time.monotonic() >= deadline:
            pytest.fail("worker did not reach the expected boundary")
        time.sleep(0.01)


def configure(runs):
    ns.set(
        runs_dir=str(runs),
        planner_mode="minimal",
        governance_mode="enforce",
        governance_failure_policy="fail_closed",
    )


def decide(episode, review, approved=True):
    return approvals.record_decision(
        episode,
        review=review,
        approved=approved,
        approver_id="reviewer",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


class Command:
    def __init__(self, directory, runs, *, timeout_ms=30_000):
        self.directory = directory
        directory.mkdir()
        self.runs = runs
        self.target = directory / "journal"
        self.episode = approvals.prepare_subprocess(
            "Append record",
            target=self.target,
            argv=[sys.executable, "-I", "-c", CHILD],
            timeout_ms=timeout_ms,
        )
        self.root = Path(ns.paths(self.episode)["dir"])
        self.review = approvals.pending_review(self.episode)
        self.checkpoint = self.review["checkpoint_id"]
        self.decision = decide(self.episode, self.review)
        self.prefix = (self.root / "events.jsonl").read_bytes()

    def release(self):
        (self.directory / "release").touch()

    def entries(self):
        return {p.suffix[1:] for p in self.directory.glob("entered.*")}

    def effects(self):
        return self.target.read_text().splitlines() if self.target.exists() else []

    def resume(self):
        return ns.resume_run(self.episode, checkpoint_id=self.checkpoint)

    def assert_success(self):
        assert len(self.entries()) == 1
        assert self.effects() == list(self.entries())
        trace = (self.root / "events.jsonl").read_bytes()
        assert trace.startswith(self.prefix)
        events = [json.loads(line) for line in trace.splitlines()]
        assert sum(e["phase"] == "plan" for e in events) == 1
        assert sum(e["phase"] == "terminate" for e in events) == 1
        (resume,) = [e for e in events if e.get("event_type") == "run.resume"]
        assert resume["payload"]["checkpoint_id"] == self.checkpoint
        for name in (
            "tool.approved",
            "tool.execution.started",
            "tool.execution.succeeded",
        ):
            (event,) = [e for e in events if e["payload"].get("event_name") == name]
            assert event["payload"]["decision_id"] == self.decision
            assert (
                event["payload"]["review_fingerprint"]
                == self.review["review_fingerprint"]
            )
        assert (
            json.loads((self.root / "final.json").read_bytes())["outcome"] == "success"
        )
        assert (self.root / "manifest.json").is_file()

    @contextmanager
    def worker(self, runs=None):
        with subprocess.Popen(
            [
                sys.executable,
                "-I",
                __file__,
                str(runs or self.runs),
                self.episode,
                self.checkpoint,
            ],
            stdout=subprocess.PIPE,
            text=True,
        ) as worker:
            try:
                yield worker
            finally:
                self.release()
                if worker.poll() is None:
                    try:
                        worker.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        worker.kill()
                        raise


@pytest.fixture
def command(tmp_path):
    previous = ns.get()
    try:
        configure(tmp_path / "runs")
        yield Command(tmp_path / "child", tmp_path / "runs")
    finally:
        ns.set(**previous)


def test_one_resume_and_immutable_retry(command):
    command.release()
    assert command.resume() == command.episode
    command.assert_success()
    sealed = snapshot(command.root)
    with pytest.raises(RunSealedError):
        command.resume()
    assert snapshot(command.root) == sealed
    command.assert_success()


@pytest.mark.parametrize("alias", ["same", "episodes", "symlink", "legacy"])
def test_competing_workers(command, alias, tmp_path):
    runs = command.runs
    if alias == "legacy":
        # Keep another episode under the canonical root during legacy lookup.
        Command(tmp_path / "sibling", command.runs)
        command.root = command.root.rename(command.runs / command.episode)
    if alias == "episodes":
        runs = command.root.parent
    if alias == "symlink":
        runs = tmp_path / "alias"
        try:
            runs.symlink_to(command.runs, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"directory symlinks unavailable: {exc}")
    with command.worker() as first:
        wait_until(command.entries)
        before = snapshot(command.root)
        original = command.entries()
        with command.worker(runs) as second:
            wait_until(lambda: second.poll() is not None or len(command.entries()) > 1)
            unchanged = snapshot(command.root) == before
            # If a duplicate got through, let it finish first. A later seal
            # failure in the owner must not conceal either physical write.
            for pid in command.entries() - original:
                (command.directory / f"release.{pid}").touch()
            second_output, _ = second.communicate(timeout=10)
        first_output, _ = first.communicate(timeout=10)
    assert len(command.effects()) == 1, command.effects()
    assert unchanged
    assert (second.returncode, second_output.strip()) == (0, "busy")
    assert (first.returncode, first_output.strip()) == (0, command.episode)
    command.assert_success()


@pytest.mark.parametrize(
    "operation", ["resume", "interrupt", "checkpoint", "grant", "revoke", "resume_run"]
)
def test_competing_session(command, operation):
    other = ns.create_session()
    other.configure(
        runs_dir=str(command.runs),
        planner_mode="minimal",
        governance_mode="enforce",
        governance_failure_policy="fail_closed",
    )

    def contend():
        with ns.session_provider().use(other):
            if operation in ("grant", "revoke"):
                return decide(
                    command.episode, command.review, approved=operation == "grant"
                )
            if operation == "resume":
                return ns.resume(
                    command.episode,
                    checkpoint_id=command.checkpoint,
                    context=other.context,
                )
            if operation == "resume_run":
                return other.resume_run(
                    command.episode, checkpoint_id=command.checkpoint
                )
            return getattr(ns, operation)(command.episode)

    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(command.resume)
        try:
            wait_until(command.entries)
            before = snapshot(command.root)
            loser = pool.submit(contend)
            wait_until(lambda: loser.done() or len(command.entries()) > 1)
            assert len(command.entries()) == 1
            with pytest.raises(RunLifecycleError, match="(?i)busy"):
                loser.result(timeout=1)
            assert snapshot(command.root) == before
        finally:
            command.release()
        assert owner.result(timeout=10) == command.episode
    command.assert_success()


def test_independent_episodes_progress(command, tmp_path):
    other = Command(tmp_path / "second", command.runs)
    with command.worker() as first, other.worker() as second:
        wait_until(lambda: command.entries() and other.entries())
        command.release()
        other.release()
        assert first.wait(timeout=10) == second.wait(timeout=10) == 0
    command.assert_success()
    other.assert_success()


def test_revocation_owns_validation_through_save(command, monkeypatch):
    from noesis.infrastructure.tool_invocation.repositories import (
        FileApprovalDecisionRepository,
    )

    saving, release = Event(), Event()
    save = FileApprovalDecisionRepository.save

    def hold(self, decision):
        saving.set()
        assert release.wait(15)
        save(self, decision)

    monkeypatch.setattr(FileApprovalDecisionRepository, "save", hold)
    command.release()
    with ThreadPoolExecutor(max_workers=2) as pool:
        revoke = pool.submit(decide, command.episode, command.review, False)
        try:
            assert saving.wait(10)
            before = snapshot(command.root)
            with pytest.raises(RunLifecycleError, match="(?i)busy"):
                pool.submit(
                    ns.resume_run,
                    command.episode,
                    checkpoint_id=command.checkpoint,
                    context=ns.session_provider().current().context,
                ).result(timeout=10)
            assert snapshot(command.root) == before
        finally:
            release.set()
        revoke.result(timeout=10)
    denied = snapshot(command.root)
    assert command.resume() == command.episode
    assert snapshot(command.root) == denied
    assert not command.entries() and not command.effects()


def test_checkpoint_is_not_available_for_mutation_during_publication(
    command, monkeypatch
):
    from noesis.usecases.run_lifecycle import RunLifecycleService

    published, release = Event(), Event()
    checkpoint = RunLifecycleService.checkpoint
    ids = []

    def hold(self, run_id, **kwargs):
        result = checkpoint(self, run_id, **kwargs)
        ids.append(run_id)
        published.set()
        assert release.wait(15)
        return result

    monkeypatch.setattr(RunLifecycleService, "checkpoint", hold)
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(
            approvals.prepare_subprocess,
            "Append record",
            target=command.target,
            argv=[sys.executable, "-I", "-c", CHILD],
        )
        try:
            assert published.wait(10)
            (episode,) = ids
            root = command.root.parent / episode
            before = snapshot(root)
            with pytest.raises(RunLifecycleError, match="(?i)busy"):
                pool.submit(
                    ns.interrupt,
                    episode,
                    context=ns.session_provider().current().context,
                ).result(10)
            assert snapshot(root) == before
        finally:
            release.set()
        assert owner.result(10) == episode
    assert approvals.pending_review(episode)["checkpoint_id"]
    assert not command.entries()


def test_session_cannot_queue_a_competing_lifecycle_change(command):
    with ThreadPoolExecutor(max_workers=2) as pool:
        owner = pool.submit(command.resume)
        try:
            wait_until(command.entries)
            before = snapshot(command.root)
            contender = pool.submit(ns.checkpoint, command.episode)
            with pytest.raises(RunLifecycleError, match="(?i)busy"):
                contender.result(timeout=3)
            assert snapshot(command.root) == before
        finally:
            command.release()
        assert owner.result(timeout=10) == command.episode
    command.assert_success()


def test_one_session_two_tasks(tmp_path):
    session = ns.create_session()
    session.configure(
        runs_dir=str(tmp_path), governance_mode="off", planner_mode="minimal"
    )
    calls = []

    async def attempt():
        entered, release = asyncio.Event(), asyncio.Event()

        async def graph(task):
            calls.append(task)
            if task == "one":
                entered.set()
                await asyncio.wait_for(release.wait(), 10)
            return "ok"

        owner = asyncio.create_task(session.solve_async(task="one", using=graph))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            before = snapshot(tmp_path / ".noesis" / "episodes")
            with pytest.raises(RunLifecycleError, match="(?i)busy"):
                await asyncio.wait_for(session.solve_async(task="two", using=graph), 3)
            assert snapshot(tmp_path / ".noesis" / "episodes") == before
        finally:
            release.set()
            await owner
        await session.solve_async(task="three", using=graph)
        assert calls == ["one", "three"]

    asyncio.run(attempt())


def test_case_variant_via_other_session(command):
    alias = command.episode.lower()
    if alias == command.episode or not (command.root.parent / alias).exists():
        pytest.skip("case-sensitive volume")
    other = ns.create_session()
    other.configure(runs_dir=str(command.runs))
    with command.worker() as owner:
        wait_until(command.entries)
        before = snapshot(command.root)
        with pytest.raises(RunLifecycleError, match="(?i)busy"):
            other.interrupt(alias)
        assert snapshot(command.root) == before
    assert owner.returncode == 0
    command.assert_success()


def test_cancellation_releases_session_and_episode(tmp_path):
    session = ns.create_session()
    session.configure(
        runs_dir=str(tmp_path), governance_mode="off", planner_mode="minimal"
    )

    async def attempt():
        entered = asyncio.Event()

        async def graph(task):
            entered.set()
            await asyncio.Event().wait()

        active = asyncio.create_task(session.solve_async(task="cancel", using=graph))
        await asyncio.wait_for(entered.wait(), 5)
        (root,) = (tmp_path / ".noesis" / "episodes").glob("ep_*")
        active.cancel()
        with pytest.raises(asyncio.CancelledError):
            await active
        assert session.interrupt(root.name)
        assert session.run("next", intuition=False) != root.name

    asyncio.run(attempt())


@pytest.mark.parametrize("explicit", [False, True])
def test_governed_action_cannot_reenter_running_session(command, explicit):
    session = ns.session_provider().current()
    calls = []

    def graph(task):
        before = snapshot(command.root.parent)
        try:
            ns.governed_act(
                goal="Append record",
                kind="shell",
                payload={"command": "test"},
                context=session if explicit else None,
            )
        except RunLifecycleError as exc:
            calls.append(("busy" in str(exc), snapshot(command.root.parent) == before))
        return "ok"

    from unittest.mock import patch

    with patch(
        "noesis.core._resolve_governed_executor",
        return_value=lambda **kwargs: calls.append("executed"),
    ):
        session.solve(task="outer", using=graph, intuition=False)
    assert calls == [(True, True)]


def test_configuration_cannot_redirect_completion(command, monkeypatch, tmp_path):
    from noesis.usecases.run_lifecycle import RunLifecycleService

    load = RunLifecycleService.load_checkpoint_for_resume
    other = tmp_path / "redirect"

    def change_store(self, *args, **kwargs):
        pointer = load(self, *args, **kwargs)
        ns.set(runs_dir=str(other))
        return pointer

    monkeypatch.setattr(RunLifecycleService, "load_checkpoint_for_resume", change_store)
    command.release()
    assert command.resume() == command.episode
    command.assert_success()
    assert not other.exists()


def test_nested_store_cannot_touch_a_seal(command):
    command.release()
    command.resume()
    command.assert_success()
    before = set(command.root.rglob("*"))
    ns.set(runs_dir=str(command.root))
    with pytest.raises(RunLifecycleError):
        ns.run("Nested attempt", intuition=False)
    assert set(command.root.rglob("*")) == before


@pytest.mark.parametrize("route", ["decision", "resume", "explicit"])
def test_foreign_checkpoint_cannot_admit(command, route):
    from noesis.domain.run_lifecycle import CheckpointConsistencyError

    pointer = command.root / "checkpoints" / command.checkpoint / "checkpoint.json"
    pointer.write_text(
        json.dumps({**json.loads(pointer.read_bytes()), "run_id": "ep_another"})
    )
    before = snapshot(command.root)
    command.release()
    with pytest.raises(CheckpointConsistencyError):
        if route == "decision":
            decide(command.episode, command.review)
        elif route == "resume":
            ns.resume(command.episode, checkpoint_id=command.checkpoint)
        else:
            ns.resume_run(
                command.episode,
                checkpoint_id=command.checkpoint,
                context=ns.session_provider().current().context,
            )
    assert snapshot(command.root) == before
    assert not command.entries() and not command.effects()


if __name__ == "__main__":
    _, store, episode, checkpoint = sys.argv
    configure(store)
    try:
        print(ns.resume_run(episode, checkpoint_id=checkpoint))
    except RunLifecycleError as exc:
        if "busy" not in str(exc).lower():
            raise
        print("busy")
