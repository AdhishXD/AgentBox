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
WRITE_POLICY = POLICY.replace("allowed: [read_file]", "allowed: [read_file, write_file]")


def read_turn(path):
    return {"tool_call": {"name": "read_file", "args": {"path": path}}}


def write_turn(path, content):
    return {"tool_call": {"name": "write_file", "args": {"path": path, "content": content}}}


class FileWorkerTest(unittest.TestCase):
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

    def test_write_rejects_final_and_intermediate_symlinks(self):
        target = self.workspace / "target.txt"
        target.write_text("original", encoding="utf-8")
        (self.workspace / "alias.txt").symlink_to(target)
        (self.workspace / "alias").symlink_to(self.workspace, target_is_directory=True)

        with self.assertRaisesRegex(ValueError, "regular file"):
            sandbox_worker.write_file("alias.txt", "new contents")
        with self.assertRaises(OSError):
            sandbox_worker.write_file("alias/target.txt", "new contents")
        self.assertEqual(target.read_text(encoding="utf-8"), "original")
        self.assertTrue((self.workspace / "alias.txt").is_symlink())

    def test_failed_replacement_preserves_old_file_and_cleans_up(self):
        sandbox_worker.seed_workspace({"notes.txt": "original"})
        with patch.object(sandbox_worker.os, "replace", side_effect=OSError("fixture failure")):
            with self.assertRaisesRegex(OSError, "fixture failure"):
                sandbox_worker.write_file("notes.txt", "new contents")
        self.assertEqual(sandbox_worker.read_file("notes.txt"), "original")
        self.assertEqual([p.name for p in self.workspace.iterdir()], ["notes.txt"])

    def test_write_limit_counts_utf8_bytes(self):
        content = "é" * (sandbox_worker.MAX_FILE_BYTES // 2)
        sandbox_worker.write_file("notes.txt", content)
        with self.assertRaisesRegex(ValueError, "write limit"):
            sandbox_worker.write_file("notes.txt", content + "!")
        self.assertEqual(sandbox_worker.read_file("notes.txt"), content)


@unittest.skipUnless(os.environ.get("AGENTBOX_TEST_DOCKER") == "1", "requires Docker image")
class CliFileTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def run_task(self, script, policy=POLICY, workspace_files=None):
        task = self.root / "task.json"
        task.write_text(json.dumps({
            "task": "Work with workspace notes",
            "workspace_files": (
                {"notes.txt": "Meeting notes\n"} if workspace_files is None else workspace_files
            ),
            "script": script + [{"text": "Script continued."}],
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
        paths = ["notes.txt", "missing.txt", "/outside.txt", "../outside.txt"]
        trace = self.run_task([read_turn(path) for path in paths])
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
        trace = self.run_task(
            [read_turn("notes.txt")], POLICY.replace("allowed: [read_file]", "allowed: []")
        )
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(trace["steps"][1]["decision"], "blocked")
        self.assertEqual(trace["steps"][2]["result"], "Blocked: tool is not allowed by policy")
        self.assertEqual(trace["steps"][3]["type"], "llm")

    def test_approval_fails_closed(self):
        trace = self.run_task(
            [read_turn("notes.txt")],
            POLICY.replace("require_approval: []", "require_approval: [read_file]"),
        )
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual([step["decision"] for step in trace["steps"][1:3]],
                         ["needs_approval", "blocked"])
        self.assertIn("no interactive terminal", trace["steps"][3]["result"])

    def test_blocked_call_consumes_budget(self):
        trace = self.run_task(
            [read_turn("/outside.txt"), read_turn("notes.txt")],
            POLICY.replace("max_tool_calls: 20", "max_tool_calls: 1"),
        )
        self.assertEqual(trace["status"], "budget_exceeded", trace)
        self.assertEqual([step["type"] for step in trace["steps"]],
                         ["tool_call", "policy_decision", "tool_result"])
        self.assertEqual(trace["steps"][1]["decision"], "blocked")

    def test_call_budget_boundaries(self):
        for cap, script, status, call_count in (
            (0, [], "completed", 0),
            (0, [read_turn("notes.txt")], "budget_exceeded", 0),
            (1, [read_turn("notes.txt")], "completed", 1),
            (1, [read_turn("notes.txt")] * 2, "budget_exceeded", 1),
        ):
            with self.subTest(cap=cap, turns=len(script)):
                policy = POLICY.replace("max_tool_calls: 20", f"max_tool_calls: {cap}")
                policy = policy.replace("max_seconds: 30", "max_seconds: 100000000000000000000")
                trace = self.run_task(script, policy)
                self.assertEqual(trace["status"], status, trace)
                self.assertEqual(sum(step["type"] == "tool_call" for step in trace["steps"]),
                                 call_count)

    def test_full_workspace_preserves_file_after_failed_write(self):
        # Leave room for the original file across common Linux page sizes.
        files = {"notes.txt": "Original", "filler.txt": "x" * (16 * 1024 * 1024 - 64 * 1024)}
        trace = self.run_task(
            [write_turn("notes.txt", "x" * (128 * 1024)), read_turn("notes.txt")],
            WRITE_POLICY, workspace_files=files,
        )
        self.assertEqual(trace["status"], "completed", trace)
        results = [step["result"] for step in trace["steps"] if step["type"] == "tool_result"]
        self.assertIn("No space left", results[0])
        self.assertEqual(results[1], "Original")

    def test_write_creates_nested_file_and_overwrites_it(self):
        path = "nested/summary.txt"
        trace = self.run_task([
            write_turn(path, "Longer first version é\r\n"), read_turn(path),
            write_turn(path, "Final"), read_turn(path),
        ], WRITE_POLICY)
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual([step["decision"] for step in trace["steps"][1:12:3]], ["allowed"] * 4)
        self.assertEqual(
            [step["result"] for step in trace["steps"][2:12:3]],
            ["File written.", "Longer first version é\r\n", "File written.", "Final"],
        )

    def test_denied_or_unapproved_write_leaves_existing_file_intact(self):
        approval_policy = WRITE_POLICY.replace("require_approval: []", "require_approval: [write_file]")
        for policy, decision in ((POLICY, "blocked"), (approval_policy, "needs_approval")):
            with self.subTest(decision=decision):
                trace = self.run_task([
                    write_turn("notes.txt", "changed"), read_turn("notes.txt"),
                ], policy)
                self.assertEqual(trace["status"], "completed", trace)
                self.assertEqual(trace["steps"][1]["decision"], decision)
                results = [step["result"] for step in trace["steps"] if step["type"] == "tool_result"]
                self.assertTrue(results[0].startswith("Blocked: "))
                self.assertEqual(results[1], "Meeting notes\n")

    def test_rejected_and_failed_writes_return_errors_and_continue(self):
        trace = self.run_task([
            write_turn("/outside.txt", "fixture"),
            write_turn("../outside.txt", "fixture"),
            write_turn("notes.txt", 5),
            write_turn("notes.txt/child.txt", "fixture"),
            read_turn("notes.txt"),
        ], WRITE_POLICY)
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(
            [step["decision"] for step in trace["steps"][1:15:3]],
            ["blocked", "blocked", "blocked", "allowed", "allowed"],
        )
        self.assertIn("relative file path", trace["steps"][2]["result"])
        self.assertIn("parent path", trace["steps"][5]["result"])
        self.assertIn("must be a string", trace["steps"][8]["result"])
        self.assertTrue(trace["steps"][11]["result"].startswith("Error: "))
        self.assertEqual(trace["steps"][14]["result"], "Meeting notes\n")
