"""Run directly with python -I against an installed wheel. No repository fixtures."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

import noesis as ns
from noesis import approvals

# Independently record the child's actual arguments and the completed file effect.
WORKER = """
import json, os, sys
from pathlib import Path
journal, value, target = sys.argv[1:]
with Path(target).open("a") as out:
    out.write(value + "\\n")
with Path(journal).open("a") as log:
    log.write(json.dumps({"argv": sys.orig_argv, "cwd": os.getcwd(),
                          "effect": Path(target).read_text()}) + "\\n")
"""


class PublicApproval(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name).resolve()
        self.target = base / "target.txt"
        self.journal = base / "effects.jsonl"
        self.argv = [sys.executable, "-I", "-c", WORKER, str(self.journal), "apply"]
        self.addCleanup(ns.set, **ns.get())
        ns.set(runs_dir=str(base / "runs"), planner_mode="minimal", governance_mode="enforce")
        self.episode = self.propose()
        self.root = Path(ns.paths(self.episode)["dir"])
        self.review = approvals.pending_review(self.episode)
        self.checkpoint = self.review["checkpoint_id"]

    def propose(self):
        return approvals.prepare_subprocess("Append record", argv=self.argv, target=self.target)

    def approve(self, *, minutes=5):
        return approvals.record_decision(
            self.episode,
            review=self.review,
            approved=True,
            approver_id="reviewer",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=minutes),
        )

    def files(self):
        return {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def assert_paused(self):
        before = self.files()
        self.assertFalse(self.journal.exists())
        self.assertEqual(ns.resume_run(self.episode, checkpoint_id=self.checkpoint), self.episode)
        self.assertEqual(self.files(), before)
        self.assertFalse(self.journal.exists())
        self.assertFalse((self.root / "final.json").exists())
        self.assertFalse((self.root / "manifest.json").exists())
        self.assertEqual(approvals.pending_review(self.episode), self.review)

    def test_review_to_effect_and_seal(self):
        self.assert_paused()
        self.assertFalse(self.target.exists())
        invocation = self.review["invocation"]
        payload = invocation["payload"]
        self.assertEqual(invocation["run_id"], self.episode)
        canonical = json.dumps(invocation, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(
            self.review["review_fingerprint"], "sha256:" + sha256(canonical.encode()).hexdigest()
        )
        self.assertEqual(
            payload["argv"], [str(Path(sys.executable).resolve()), *self.argv[1:], str(self.target)]
        )
        self.assertEqual(payload["cwd"], str(self.target.parent))
        self.assertEqual(payload["env"], {})
        self.assertEqual(payload["timeout_ms"], 30_000)
        self.assertEqual(invocation["preflight"]["witness"]["target"], str(self.target))

        decision = self.approve()
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.target.exists())
        self.assertEqual(ns.resume_run(self.episode, checkpoint_id=self.checkpoint), self.episode)
        effects = self.journal.read_bytes()
        self.assertEqual(
            [json.loads(line) for line in effects.splitlines()],
            [{"argv": payload["argv"], "cwd": payload["cwd"], "effect": "apply\n"}],
        )
        final = json.loads((self.root / "final.json").read_text())
        self.assertEqual((final["episode_id"], final["outcome"]), (self.episode, "success"))
        manifest = json.loads((self.root / "manifest.json").read_text())
        self.assertEqual(manifest["episode_id"], self.episode)
        files = {item["name"]: item["sha256"] for item in manifest["files"]}
        self.assertTrue({"events.jsonl", "final.json"} <= files.keys())
        for name, digest in files.items():
            self.assertEqual(digest, "sha256:" + sha256((self.root / name).read_bytes()).hexdigest())

        events = [json.loads(line) for line in (self.root / "events.jsonl").read_text().splitlines()]
        self.assertEqual(sum(e["phase"] == "plan" for e in events), 1)
        (candidate,) = [
            e
            for e in events
            if e["phase"] == "action_candidate"
            and e["payload"]["action_candidate_id"] == invocation["governance"]["candidate_id"]
        ]
        self.assertEqual(candidate["payload"]["payload"], payload)
        (resumed,) = [e for e in events if e.get("event_type") == "run.resume"]
        self.assertEqual(resumed["payload"]["checkpoint_id"], self.checkpoint)

        def tool(name):
            (event,) = [e for e in events if e["payload"].get("event_name") == "tool." + name]
            return event

        pending = tool("approval.pending")
        approved, started, succeeded = (
            tool("approved"),
            tool("execution.started"),
            tool("execution.succeeded"),
        )
        for event in [pending, approved, started, succeeded]:
            self.assertEqual(event["payload"]["review_fingerprint"], self.review["review_fingerprint"])
            self.assertEqual(event["payload"]["draft_id"], invocation["draft_id"])
        for event in [approved, started, succeeded]:
            self.assertEqual(event["payload"]["decision_id"], decision)
        self.assertEqual(approved["payload"]["approver_id"], "reviewer")
        self.assertEqual(succeeded["payload"]["argv"], payload["argv"])
        self.assertEqual(succeeded["payload"]["cwd"], payload["cwd"])
        self.assertEqual(succeeded["payload"]["exit_code"], 0)
        self.assertEqual(started["caused_by"], approved["id"])
        self.assertEqual(succeeded["caused_by"], started["id"])
        by_id = {e["id"]: e for e in events}
        chain = []
        event = approved
        while event.get("caused_by"):
            event = by_id[event["caused_by"]]
            self.assertNotIn(event["id"], chain)
            chain.append(event["id"])
        self.assertTrue({candidate["id"], pending["id"], resumed["id"]} <= set(chain))

        sealed = self.files()
        with self.assertRaises(approvals.RunSealedError):
            ns.resume_run(self.episode, checkpoint_id=self.checkpoint)
        with self.assertRaises(approvals.RunSealedError):
            self.approve()
        self.assertEqual(self.files(), sealed)
        self.assertEqual(self.journal.read_bytes(), effects)
        self.assertEqual(self.target.read_text(), "apply\n")

    def test_process_success_alone_does_not_establish_the_effect(self):
        episode = approvals.prepare_subprocess(
            "Append record", argv=[sys.executable, "-I", "-c", "pass"], target=self.target
        )
        review = approvals.pending_review(episode)
        approvals.record_decision(
            episode,
            review=review,
            approved=True,
            approver_id="reviewer",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
        paths = ns.paths(episode)
        events = [json.loads(line) for line in Path(paths["events"]).read_text().splitlines()]
        (result,) = [e for e in events if e["payload"].get("event_name") == "tool.execution.succeeded"]
        self.assertEqual(result["payload"]["exit_code"], 0)
        self.assertEqual(
            json.loads((Path(paths["dir"]) / "final.json").read_text())["verification_status"], "unverified"
        )
        self.assertFalse(self.target.exists())
        self.assertFalse(self.journal.exists())

    def test_failed_process_is_sealed_as_error(self):
        unavailable = self.target.with_name("nonexecutable")
        unavailable.write_text("cannot launch")
        for code, timeout, exit_code in [
            (None, 30_000, None),
            ("raise SystemExit(6)", 30_000, 6),
            ("import time; time.sleep(5)", 1, None),
        ]:
            with self.subTest(code=code):
                episode = approvals.prepare_subprocess(
                    "Append record", argv=[str(unavailable)] if code is None else [sys.executable, "-I", "-c", code],
                    target=self.target, timeout_ms=timeout,
                )
                review = approvals.pending_review(episode)
                approvals.record_decision(
                    episode, review=review, approved=True, approver_id="reviewer",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )
                ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])
                root = Path(ns.paths(episode)["dir"])
                events = [json.loads(line) for line in (root / "events.jsonl").read_text().splitlines()]
                (failed,) = [e for e in events if e["payload"].get("event_name") == "tool.execution.failed"]
                self.assertEqual(failed["payload"].get("exit_code"), exit_code)
                phases = {e["phase"]: e["payload"] for e in events}
                self.assertEqual(phases["act"]["outcome"], "error")
                self.assertEqual(phases["terminate"]["status"], "error")
                state = json.loads((root / "state.json").read_text())
                self.assertEqual(state["outcomes"]["status"], "error")
                summary = json.loads((root / "summary.json").read_text())
                self.assertEqual((summary["adapter_result"], summary["outcome"]), ("error", "error"))
                final = json.loads((root / "final.json").read_text())
                self.assertEqual((final["outcome"], final["verification_status"]), ("error", "not_applicable"))
                with self.assertRaises(approvals.RunSealedError):
                    ns.resume_run(episode, checkpoint_id=review["checkpoint_id"])

    def test_same_draft_grant_survives_checkpoint_and_restored_preflight(self):
        self.approve()
        checkpoint = ns.checkpoint(self.episode)["checkpoint_id"]
        self.assertNotEqual(checkpoint, self.checkpoint)
        self.target.write_text("changed")
        ns.resume_run(self.episode, checkpoint_id=checkpoint)
        self.assertFalse(self.journal.exists())
        self.target.unlink()
        ns.resume_run(self.episode, checkpoint_id=checkpoint)
        self.assertEqual(self.target.read_text(), "apply\n")
        self.assertEqual(len(self.journal.read_text().splitlines()), 1)

    def test_wrong_review_or_episode(self):
        other = self.propose()
        for episode, index in [(self.episode, -2), (self.episode, -1), (other, None)]:
            review = deepcopy(self.review)
            if index is not None:
                review["invocation"]["payload"]["argv"][index] += ".changed"
            with self.assertRaises(approvals.ApprovalDecisionBindingError):
                approvals.record_decision(
                    episode,
                    review=review,
                    approved=True,
                    approver_id="reviewer",
                    expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                )
        self.approve()
        other_review = approvals.pending_review(other)
        ns.resume_run(other, checkpoint_id=other_review["checkpoint_id"])
        self.assertEqual(approvals.pending_review(other), other_review)
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.target.exists())

    def test_stale_expired_and_revoked_then_fresh(self):
        self.approve(minutes=-1)
        self.assert_paused()
        self.approve()
        approvals.record_decision(self.episode, review=self.review, approved=False, approver_id="reviewer")
        self.assert_paused()
        self.approve()
        ns.set(governance_mode="off")
        self.assert_paused()
        ns.set(governance_mode="enforce")
        self.target.write_text("concurrent change")
        self.assert_paused()
        self.assertEqual(self.target.read_text(), "concurrent change")
        self.target.unlink()
        self.approve()
        self.assertEqual(ns.resume_run(self.episode, checkpoint_id=self.checkpoint), self.episode)
        self.assertEqual(self.target.read_text(), "apply\n")
        self.assertEqual(len(self.journal.read_text().splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
