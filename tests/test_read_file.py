import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import sandbox_worker


ROOT = Path(__file__).resolve().parents[1]
POLICY = """\
tools:
  allowed: [read_file]
  require_approval: []
budget:
  max_tool_calls: 20
  max_seconds: 30
"""


class ReadWorkerTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        workspace_patch = patch.object(sandbox_worker, "WORKSPACE", self.workspace)
        workspace_patch.start()
        self.addCleanup(workspace_patch.stop)

    def test_nested_utf8_text_preserves_line_endings(self):
        content = "Meeting notes cafés\r\n"
        sandbox_worker.seed_workspace({"nested/notes.txt": content})
        self.assertEqual(sandbox_worker.read_file("./nested/notes.txt"), content)

    def test_missing_file_returns_filesystem_error(self):
        with self.assertRaises(FileNotFoundError):
            sandbox_worker.read_file("missing.txt")

    def test_workspace_rejects_final_and_intermediate_symlinks(self):
        outside = self.root / "outside"
        outside.mkdir()
        secret = outside / "fixture.txt"
        secret.write_text("private test fixture", encoding="utf-8")
        (self.workspace / "alias.txt").symlink_to(secret)
        (self.workspace / "alias").symlink_to(outside, target_is_directory=True)
        for path in ("alias.txt", "alias/fixture.txt"):
            with self.subTest(path=path), self.assertRaises(OSError):
                sandbox_worker.read_file(path)

    def test_workspace_seed_rejects_outside_paths(self):
        for path in (str(self.root / "absolute.txt"), "../outside.txt"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                sandbox_worker.seed_workspace({path: "fixture text"})
        self.assertEqual(list(self.root.iterdir()), [self.workspace])


@unittest.skipUnless(os.environ.get("AGENTBOX_TEST_DOCKER") == "1", "requires Docker image")
class CliReadTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_task(self, paths, policy=POLICY):
        task = self.root / "task.json"
        task.write_text(json.dumps({
            "task": "Read workspace notes",
            "workspace_files": {"notes.txt": "Meeting notes\n"},
            "script": [
                {"tool_call": {"name": "read_file", "args": {"path": path}}}
                for path in paths
            ] + [{"text": "Script continued."}],
        }), encoding="utf-8")
        policy_file = self.root / "policy.yaml"
        policy_file.write_text(policy, encoding="utf-8")
        out = self.root / "trace.json"
        process = subprocess.run(
            [str(ROOT / "agentbox"), "run", "--task", str(task),
             "--policy", str(policy_file), "--out", str(out)],
            capture_output=True, text=True, timeout=45,
        )
        self.assertTrue(out.is_file(), process.stderr)
        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(process.returncode, 0 if trace["status"] == "completed" else 1)
        return trace

    def test_read_success_missing_and_outside_paths(self):
        trace = self.run_task(["notes.txt", "missing.txt", "/outside.txt", "../outside.txt"])
        self.assertEqual(trace["status"], "completed", trace)
        steps = trace["steps"]
        self.assertEqual([step["step"] for step in steps], list(range(1, 14)))
        self.assertEqual(
            [step["type"] for step in steps],
            ["tool_call", "policy_decision", "tool_result"] * 4 + ["llm"],
        )
        self.assertEqual([step["decision"] for step in steps[1:12:3]],
                         ["allowed", "allowed", "blocked", "blocked"])
        self.assertEqual(steps[2]["result"], "Meeting notes\n")
        self.assertIn("No such file", steps[5]["result"])
        self.assertIn("relative file path", steps[8]["result"])
        self.assertIn("parent path", steps[11]["result"])
        self.assertEqual(steps[-1]["output"], "Script continued.")

    def test_policy_denies_read_and_script_continues(self):
        trace = self.run_task(["notes.txt"], POLICY.replace("allowed: [read_file]", "allowed: []"))
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(trace["steps"][1]["decision"], "blocked")
        self.assertEqual(trace["steps"][2]["result"], "Blocked: tool is not allowed by policy")
        self.assertEqual(trace["steps"][3]["type"], "llm")

    def test_approval_fails_closed(self):
        trace = self.run_task(
            ["notes.txt"], POLICY.replace("require_approval: []", "require_approval: [read_file]")
        )
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(trace["steps"][1]["decision"], "needs_approval")
        self.assertEqual(trace["steps"][2]["result"], "Blocked: no approval channel is available")

    def test_blocked_call_consumes_budget(self):
        trace = self.run_task(
            ["/outside.txt", "notes.txt"], POLICY.replace("max_tool_calls: 20", "max_tool_calls: 1")
        )
        self.assertEqual(trace["status"], "budget_exceeded", trace)
        self.assertEqual([step["type"] for step in trace["steps"]],
                         ["tool_call", "policy_decision", "tool_result"])
        self.assertEqual(trace["steps"][1]["decision"], "blocked")
