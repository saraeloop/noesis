"""Exercise the public console script from a temporary workspace without a model."""

from importlib.util import find_spec
import json
import os
import shlex
from pathlib import Path
import subprocess
import sysconfig
from tempfile import TemporaryDirectory
import unittest


class CLICompatibility(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "flow.py").write_text(
            'from pathlib import Path\n'
            'class Flow:\n'
            '    def invoke(self, payload):\n'
            '        with Path("calls").open("a") as f:\n'
            '            f.write("invoked\\n")\n'
            '        return {"answer": "ok"}\n'
            'def make():\n'
            '    return Flow()\n'
        )

    def cli(self, *args, stdin="", status=0):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("NOESIS_", "PYTHON"))}
        env["NOESIS_LEARN_HOME"] = str(self.root / "learn")
        proc = subprocess.run(
            [str(Path(sysconfig.get_path("scripts")) / "noesis"), *args],
            cwd=self.root, env=env, text=True, input=stdin, capture_output=True, timeout=30,
        )
        self.assertEqual(proc.returncode, status, proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)
        return proc.stdout

    def test_solve_then_list_and_show(self):
        result = json.loads(self.cli(
            "solve", "flow.py", "--stdin", "-P", "off", "-s", "17",
            "--tags", '{"case":"cli"}', "-j", stdin="offline task",
        ))
        self.assertEqual(set(result), {"episode_id"})
        eid = result["episode_id"]
        self.assertEqual((self.root / "calls").read_text(), "invoked\n")
        rows = json.loads(self.cli("list", "--limit", "1", "--strict-manifest", "--json"))
        self.assertEqual([row["episode_id"] for row in rows], [eid])
        self.assertEqual(rows[0]["manifest_status"], "ok")
        self.assertEqual(self.cli("list", "-q").strip(), eid)
        summary = json.loads(self.cli("show", eid, "-j"))
        self.assertEqual(summary["episode_id"], eid)
        self.assertEqual(summary["task"], "offline task")
        self.assertEqual(summary["tags"]["case"], "cli")
        self.assertEqual(summary["seed"], 17)
        self.assertFalse(summary["flags"]["intuition"])
        self.assertIn("metrics", summary)

    def test_version_and_usage(self):
        version = json.loads(self.cli("version", "--json"))["noesis"]
        self.assertEqual(self.cli("--version").strip(), f"Noesis {version}")
        for args in (("veiw",), ("view",), ("--bad",), ("artifacts", "verify", "--bad")):
            with self.subTest(args=args):
                self.assertEqual(self.cli(*args, status=2), "")

    def test_invalid_invocation_never_calls_flow(self):
        self.cli("solve", "flow.py", "task", "--tags", "[]", status=2)
        self.cli("solve", "flow.py", status=2)
        self.cli("show", status=2)
        self.cli("list", "--limit", "bad", status=2)
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(json.loads(self.cli("list", "-j")), [])

    def test_quiet_and_help(self):
        for command in ("list", "show", "solve"):
            self.assertIn("--json", self.cli(command, "--help"))
        self.assertEqual(self.cli("solve", "flow.py", "quiet", "--no-intuition", "-q"), "")
        self.assertEqual(self.cli("show", self.cli("list", "-q").strip(), "-q"), "")

    def test_help_examples_run_on_a_clean_install(self):
        from noesis.cli.content.help import build_help_screen

        banner = self.cli()
        help_text = self.cli("help")
        examples = [line.strip()[2:] for line in help_text.splitlines() if line.strip().startswith("$ ")]
        self.assertEqual(examples, list(build_help_screen("test").examples))
        self.assertEqual(examples[0], 'noesis run "Draft release notes"')
        self.assertIn(examples[0], banner)
        for text in (banner, help_text, self.cli("--help")):
            self.assertNotRegex(text, r"\bnew\b|solve react")
        for example in examples:
            with self.subTest(example=example):
                program, *args = shlex.split(example)
                self.assertEqual(program, "noesis")
                self.cli(*args)
        rows = json.loads(self.cli("ps", "--json"))["episodes"]
        self.assertEqual([row["task"] for row in rows], ["Draft release notes"])

    def test_new_is_an_experimental_placeholder(self):
        for kind in ("flow", "policy"):
            result = json.loads(self.cli("new", kind, "starter", "-j"))
            self.assertEqual(result["status"], "todo")
            self.assertEqual(result["kind"], kind)
            self.assertEqual(result["name"], "starter")
        self.assertEqual(self.cli("new", "flow", "starter", "-q"), "")
        self.assertFalse(list(self.root.rglob("*starter*")))
        self.cli("new", "unknown", "starter", status=2)

    def test_migrate_optional_codemod(self):
        source = self.root / "legacy.py"
        old = "from noesis.state.store import EpisodeStore\n"
        source.write_text(old)
        self.assertIn("--dry-run", self.cli("migrate", "--help"))
        if find_spec("libcst") is None:
            self.assertIn("noesis-core[migrate]", self.cli("migrate", source.name, status=1))
            self.assertEqual(source.read_text(), old)
            return
        preview = json.loads(self.cli("migrate", "--dry-run", source.name, "-j"))
        self.assertEqual(preview["changed_files"], 1)
        self.assertEqual(source.read_text(), old)
        self.assertEqual(json.loads(self.cli("migrate", source.name, "--json")), preview)
        self.assertEqual(source.read_text(), "from noesis.episode import EpisodeIndex\n")
        self.assertEqual(json.loads(self.cli("migrate", source.name, "-j"))["changed_files"], 0)

    def test_modern_envelopes(self):
        eid = json.loads(self.cli("solve", "flow.py", "test", "--no-intuition", "-j"))["episode_id"]
        self.assertEqual(json.loads(self.cli("ps", "-j"))["episodes"][0]["episode_id"], eid)
        for command in ("list", "ps"):
            with self.subTest(command=command):
                copied = next(word for word in self.cli(command).split() if word.startswith("ep_"))
                self.assertEqual(copied, eid)
                self.assertEqual(self.cli(command, "-q").strip(), eid)
                view = json.loads(self.cli("view", copied, "--fail-on-invalid", "-j"))
                self.assertEqual(view["episode_id"], eid)
                self.assertEqual(view["dashboard"]["header"]["task"], "test")
                self.assertEqual(view["dashboard"]["validation_issues"], [])


if __name__ == "__main__":
    unittest.main()
